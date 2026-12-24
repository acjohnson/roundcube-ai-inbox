import logging
import queue
import re
import threading
import time
from datetime import date, timedelta

import pymysql
import pymysql.cursors
from pymysql.err import OperationalError

from config import Config
from due_dates import compute_due_bucket, parse_due_date, parse_roundcube_preferences

log = logging.getLogger(__name__)

_KNOWN_OPS = ("add", "update", "cancel", "complete", "none")

PRIORITIES = ("high", "normal", "low")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9_]*$")
_INT_RE = re.compile(r"^-?\d+$")

# Index names (checked before adding, so migrations are idempotent and
# tolerate admins having added the user_id columns by hand).
_ITEMS_USER_STATUS_INDEX = "idx_user_status"
_RUNS_USER_STARTED_INDEX = "idx_user_started_at"
_EMAILS_OLD_UNIQUE = "uq_uid_folder"
_EMAILS_NEW_UNIQUE = "uq_user_uid_folder"


# --- Connection pooling + retry -------------------------------------------
# The worker is single-threaded and sequential, but it opens a connection
# for almost every query; pooling avoids a TCP/auth handshake per query.
# A pooled connection is only reused after rollback() on release (so no
# transaction/snapshot leaks between operations) and ping(reconnect=True)
# on checkout (so a connection killed by a server restart/timeout is
# discarded and replaced). Physical connects retry transient
# OperationalErrors with exponential backoff.
_CONNECT_MAX_ATTEMPTS = 3
_CONNECT_RETRY_DELAY = 1.0  # base seconds, doubles each attempt
_POOL_MAX_IDLE = 4
_pool_lock = threading.Lock()
_pools = {}  # pool key -> queue.Queue of idle physical connections


def _pool_key():
    # Includes the password so changing credentials never reuses a stale
    # pool; the key is only held in memory and never logged.
    return (Config.DB_HOST, Config.DB_PORT, Config.DB_NAME,
            Config.DB_USER, Config.DB_PASSWORD)


def _pool_for(key):
    with _pool_lock:
        pool = _pools.get(key)
        if pool is None:
            pool = queue.Queue(maxsize=_POOL_MAX_IDLE)
            _pools[key] = pool
        return pool


def _discard(conn):
    try:
        conn.close()
    except Exception:
        pass


def _release(conn, pool):
    try:
        conn.rollback()
    except Exception:
        _discard(conn)
        return
    try:
        pool.put_nowait(conn)
    except queue.Full:
        _discard(conn)


class _PooledConnection:
    """Wrapper whose close() returns the connection to the pool."""

    __slots__ = ("_conn", "_pool", "_closed")

    def __init__(self, conn, pool):
        self._conn = conn
        self._pool = pool
        self._closed = False

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        _release(self._conn, self._pool)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _new_connection():
    last_error = None
    for attempt in range(1, _CONNECT_MAX_ATTEMPTS + 1):
        try:
            return pymysql.connect(
                host=Config.DB_HOST,
                port=Config.DB_PORT,
                database=Config.DB_NAME,
                user=Config.DB_USER,
                password=Config.DB_PASSWORD,
                charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor,
                autocommit=False,
            )
        except OperationalError as e:
            last_error = e
            if attempt < _CONNECT_MAX_ATTEMPTS:
                delay = _CONNECT_RETRY_DELAY * (2 ** (attempt - 1))
                log.warning("Database connection attempt %d/%d failed: %s. "
                            "Retrying in %ss...", attempt, _CONNECT_MAX_ATTEMPTS, e, delay)
                time.sleep(delay)
    raise last_error


def get_connection():
    pool = _pool_for(_pool_key())
    while True:
        try:
            conn = pool.get_nowait()
        except queue.Empty:
            return _PooledConnection(_new_connection(), pool)
        try:
            conn.ping(reconnect=True)
            return _PooledConnection(conn, pool)
        except Exception as e:
            log.warning("Discarding stale pooled DB connection (%s); "
                        "opening a fresh one", e)
            _discard(conn)


def _reset_connection_pool():
    """Close all pooled connections. For tests."""
    with _pool_lock:
        pools = list(_pools.values())
        _pools.clear()
    for pool in pools:
        while True:
            try:
                _discard(pool.get_nowait())
            except queue.Empty:
                break


# --------------------------------------------------------------------------
# Schema / migrations
# --------------------------------------------------------------------------

def _column_exists(cur, table, column):
    cur.execute(
        "SELECT COUNT(*) AS cnt FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (Config.DB_NAME, table, column),
    )
    row = cur.fetchone()
    return bool(row and row["cnt"])


def _add_column_if_missing(cur, table, column, definition):
    """``table``/``column``/``definition`` are internal constants only."""
    if _column_exists(cur, table, column):
        return False
    cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    log.info("Migration: added %s.%s", table, column)
    return True


def _index_exists(cur, table, index_name):
    cur.execute(
        "SELECT COUNT(*) AS cnt FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s",
        (Config.DB_NAME, table, index_name),
    )
    row = cur.fetchone()
    return bool(row and row["cnt"])


def _add_index_if_missing(cur, table, index_name, columns):
    if _index_exists(cur, table, index_name):
        return False
    cur.execute(f"ALTER TABLE {table} ADD INDEX {index_name} ({columns})")
    log.info("Migration: added index %s on %s (%s)", index_name, table, columns)
    return True


def init_db():
    """Create tables if they don't exist; migrate existing ones in place.

    Migrations are idempotent (checked before adding) and tolerate the
    ``user_id`` columns on ai_inbox_items/ai_inbox_runs already having been
    added manually by an admin following the plugin README.
    """
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_inbox_emails (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT UNSIGNED NULL,
                uid VARCHAR(255) NOT NULL,
                folder VARCHAR(255) NOT NULL DEFAULT 'INBOX',
                subject TEXT,
                sender TEXT,
                date DATETIME,
                processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uq_user_uid_folder (user_id, uid, folder)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_inbox_items (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT UNSIGNED NULL,
                title TEXT NOT NULL,
                description TEXT,
                due_bucket VARCHAR(50) NOT NULL DEFAULT 'other',
                due_date DATE NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                source_uid VARCHAR(255),
                source_folder VARCHAR(255) DEFAULT 'INBOX',
                source_subject TEXT,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                KEY idx_user_status (user_id, status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_inbox_runs (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT UNSIGNED NULL,
                started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at DATETIME,
                emails_processed INT DEFAULT 0,
                items_added INT DEFAULT 0,
                items_updated INT DEFAULT 0,
                items_cancelled INT DEFAULT 0,
                items_completed INT DEFAULT 0,
                error TEXT,
                KEY idx_user_started_at (user_id, started_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        # --- Columns (checked before adding) ---
        _add_column_if_missing(cur, "ai_inbox_emails", "user_id", "INT UNSIGNED NULL AFTER id")
        _add_column_if_missing(cur, "ai_inbox_items", "user_id", "INT UNSIGNED NULL AFTER id")
        _add_column_if_missing(cur, "ai_inbox_runs", "user_id", "INT UNSIGNED NULL AFTER id")
        _add_column_if_missing(cur, "ai_inbox_items", "due_date", "DATE NULL AFTER due_bucket")
        _add_column_if_missing(
            cur, "ai_inbox_items", "source_folder", "VARCHAR(255) DEFAULT 'INBOX' AFTER source_uid"
        )

        # Per-email decision columns (plugin PR #8 feature detection):
        # the plugin turns its email-detail features on only when ALL of
        # these exist, so create them together in this one migration
        # step. Old rows stay NULL (they predate decision recording).
        # message_id is trimmed, with angle brackets, and capped to fit
        # VARCHAR(998); the lookup index uses a prefix because the full
        # column is too wide to index on utf8mb4.
        _add_column_if_missing(
            cur, "ai_inbox_emails", "message_id", "VARCHAR(998) NULL AFTER processed_at")
        _add_column_if_missing(
            cur, "ai_inbox_emails", "decision", "VARCHAR(20) NULL AFTER message_id")
        _add_column_if_missing(
            cur, "ai_inbox_emails", "reason", "TEXT NULL AFTER decision")
        _add_column_if_missing(
            cur, "ai_inbox_emails", "priority", "VARCHAR(10) NULL AFTER reason")
        _add_column_if_missing(
            cur, "ai_inbox_emails", "user_decision", "VARCHAR(10) NULL AFTER priority")
        _add_column_if_missing(
            cur, "ai_inbox_items", "priority",
            "VARCHAR(10) NOT NULL DEFAULT 'normal' AFTER source_subject")
        _add_index_if_missing(
            cur, "ai_inbox_emails", "idx_user_message_id",
            "user_id, message_id(191)")

        # --- ai_inbox_emails unique key: (uid, folder) -> (user_id, uid, folder) ---
        # Must run after user_id exists. Pre-existing rows all have
        # user_id NULL, and NULLs are distinct in a MySQL unique index, so
        # creating the new key cannot fail on their duplicates.
        has_old_unique = _index_exists(cur, "ai_inbox_emails", _EMAILS_OLD_UNIQUE)
        has_new_unique = _index_exists(cur, "ai_inbox_emails", _EMAILS_NEW_UNIQUE)
        if has_old_unique and not has_new_unique:
            cur.execute(
                "ALTER TABLE ai_inbox_emails "
                f"DROP INDEX {_EMAILS_OLD_UNIQUE}, "
                f"ADD UNIQUE KEY {_EMAILS_NEW_UNIQUE} (user_id, uid, folder)"
            )
            log.info("Migration: ai_inbox_emails unique key is now (user_id, uid, folder)")
        elif has_old_unique and has_new_unique:
            # Interrupted earlier migration: finish dropping the old key.
            cur.execute(f"ALTER TABLE ai_inbox_emails DROP INDEX {_EMAILS_OLD_UNIQUE}")
            log.info("Migration: dropped legacy ai_inbox_emails unique key")
        elif not has_new_unique:
            cur.execute(
                f"ALTER TABLE ai_inbox_emails ADD UNIQUE KEY {_EMAILS_NEW_UNIQUE} (user_id, uid, folder)"
            )
            log.info("Migration: added ai_inbox_emails unique key (user_id, uid, folder)")

        # --- Indexes ---
        _add_index_if_missing(cur, "ai_inbox_items", _ITEMS_USER_STATUS_INDEX, "user_id, status")
        _add_index_if_missing(cur, "ai_inbox_runs", _RUNS_USER_STARTED_INDEX, "user_id, started_at")

        conn.commit()
    finally:
        cur.close()
        conn.close()
    log.info("Database initialized")


# --------------------------------------------------------------------------
# Roundcube user resolution / ownership backfill
# --------------------------------------------------------------------------

def _users_table_name():
    prefix = Config.ROUNDCUBE_DB_PREFIX or ""
    if not _PREFIX_RE.match(prefix):
        raise ValueError(f"Invalid ROUNDCUBE_DB_PREFIX {prefix!r}: must be alphanumeric/underscore")
    return f"{prefix}users"


def resolve_roundcube_user_id():
    """Resolve this worker's Roundcube ``users.user_id`` by username.

    Primary match is exact: ``username = ROUNDCUBE_USER`` (default
    IMAP_USER), optionally narrowed by ``mail_host = ROUNDCUBE_MAIL_HOST``
    when set. Roundcube, however, stores ``users.username`` as the login
    name it resolved at first login -- commonly the full email address
    even when the mailbox is configured with the bare local part (and
    vice versa). So when the exact match finds nothing, one inferred
    form is tried, still optionally narrowed by mail_host:

    - configured bare ``acjohnson`` -> rows like ``acjohnson@<domain>``
    - configured ``acjohnson@some.domain`` -> bare ``acjohnson``

    Returns the user_id when exactly one row matches, or ``None`` when
    there is no match (Roundcube creates the row at first login) or more
    than one match -- callers must not guess in either case.
    """
    username = Config.ROUNDCUBE_USER
    mail_host = Config.ROUNDCUBE_MAIL_HOST or ""
    table = _users_table_name()

    def fetch(where, params):
        sql = f"SELECT user_id, username FROM `{table}` WHERE {where}"
        params = list(params)
        if mail_host:
            sql += " AND mail_host = %s"
            params.append(mail_host)
        conn = get_connection()
        cur = conn.cursor()
        try:
            cur.execute(sql, params)
            return cur.fetchall()
        finally:
            cur.close()
            conn.close()

    rows = fetch("username = %s", [username])
    inferred = False
    if not rows:
        if "@" in username:
            local_part = username.split("@", 1)[0]
            rows = fetch("username = %s", [local_part])
            tried = f"exact {username!r} or bare local-part {local_part!r}"
        else:
            # LEFT() instead of LIKE so a % or _ in the username cannot
            # widen the match; the trailing @ anchors the local part.
            prefix = username + "@"
            rows = fetch("LEFT(username, %s) = %s", [len(prefix), prefix])
            tried = f"exact {username!r} or {prefix + '…'!r}"
        inferred = bool(rows)

    if len(rows) == 1:
        if inferred:
            log.info(
                "Resolved Roundcube user %r to stored username %r "
                "(user_id=%s)%s",
                username,
                rows[0]["username"],
                rows[0]["user_id"],
                f" with mail_host {mail_host!r}" if mail_host else "",
            )
        return int(rows[0]["user_id"])
    if not rows:
        log.error(
            "No Roundcube user found in %s.%s%s (tried %s). Roundcube "
            "stores users.username as resolved at first login -- often "
            "the full email address; set ROUNDCUBE_USER to the stored "
            "username if it differs. The row is created at first login; "
            "the user may not have logged in yet. Not processing mail "
            "this cycle; will retry.",
            Config.DB_NAME,
            table,
            f" with mail_host {mail_host!r}" if mail_host else "",
            tried,
        )
        return None
    candidates = ", ".join(sorted({str(r["username"]) for r in rows}))
    log.error(
        "Ambiguous Roundcube user: %d rows in %s.%s match username %r%s "
        "(candidates: %s). Set ROUNDCUBE_USER to the full stored username "
        "and/or ROUNDCUBE_MAIL_HOST to identify this worker's mailbox. "
        "Not processing mail this cycle; will retry.",
        len(rows),
        Config.DB_NAME,
        table,
        username,
        f" with mail_host {mail_host!r}" if mail_host else "",
        candidates,
    )
    return None


def get_user_preferences(user_id):
    """Parsed Roundcube preferences dict for a user ({} on any problem).

    Corrupt/missing preferences — including a users table without a
    preferences column — must never fail a cycle, so failures log and
    return {} (callers fall back to the next timezone option).
    """
    table = _users_table_name()
    try:
        conn = get_connection()
        cur = conn.cursor()
        try:
            cur.execute(f"SELECT preferences FROM `{table}` WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
        finally:
            cur.close()
            conn.close()
    except Exception as e:
        log.warning("Could not read preferences for user_id=%s (%s); ignoring them",
                    user_id, e)
        return {}
    if not row:
        log.warning("No %s row for user_id=%s when reading preferences", table, user_id)
        return {}
    return parse_roundcube_preferences(row.get("preferences"))


def count_roundcube_users():
    """Total number of rows in Roundcube's users table."""
    table = _users_table_name()
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT COUNT(*) AS cnt FROM `{table}`")
        row = cur.fetchone()
    finally:
        cur.close()
        conn.close()
    return int(row["cnt"]) if row else 0


def null_user_row_counts():
    """Count NULL-owner rows in all three tables (one cheap query).

    This is the steady-state auto-backfill check: once no NULL rows
    remain it costs exactly this single indexed query per cycle.
    """
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT
              (SELECT COUNT(*) FROM ai_inbox_emails WHERE user_id IS NULL) AS emails,
              (SELECT COUNT(*) FROM ai_inbox_items WHERE user_id IS NULL) AS items,
              (SELECT COUNT(*) FROM ai_inbox_runs WHERE user_id IS NULL) AS runs
        """)
        row = cur.fetchone()
    finally:
        cur.close()
        conn.close()
    return {
        "ai_inbox_emails": int(row["emails"]) if row else 0,
        "ai_inbox_items": int(row["items"]) if row else 0,
        "ai_inbox_runs": int(row["runs"]) if row else 0,
    }


def null_owner_email_folders():
    """Map of folder -> NULL-owner ai_inbox_emails row count."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT folder, COUNT(*) AS cnt FROM ai_inbox_emails "
            "WHERE user_id IS NULL GROUP BY folder ORDER BY folder"
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    return {str(row["folder"]): int(row["cnt"]) for row in rows}


def get_null_owner_emails(folder):
    """NULL-owner ai_inbox_emails rows (id/uid/subject/sender) for a folder."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT id, uid, subject, sender FROM ai_inbox_emails "
            "WHERE user_id IS NULL AND folder = %s ORDER BY id ASC",
            (folder,),
        )
        rows = list(cur.fetchall())
    finally:
        cur.close()
        conn.close()
    return rows


def claim_null_user_rows(user_id):
    """Assign NULL-owner rows in all three tables to ``user_id``.

    One transaction. A NULL-owner email that duplicates one this user
    already processed (same uid+folder — the (user_id, uid, folder)
    unique key) is deleted instead of failing the claim, as are exact
    duplicates among the NULL rows themselves (keeping the lowest id).
    Idempotent.
    """
    counts = {}
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """DELETE e FROM ai_inbox_emails e
               JOIN ai_inbox_emails existing
                 ON existing.user_id = %s AND existing.uid = e.uid
                AND existing.folder = e.folder
               WHERE e.user_id IS NULL""",
            (user_id,),
        )
        deleted_duplicates = cur.rowcount or 0
        cur.execute(
            """DELETE e FROM ai_inbox_emails e
               JOIN ai_inbox_emails keep
                 ON keep.user_id IS NULL AND keep.uid = e.uid
                AND keep.folder = e.folder AND keep.id < e.id
               WHERE e.user_id IS NULL"""
        )
        deleted_duplicates += cur.rowcount or 0

        for table in ("ai_inbox_emails", "ai_inbox_items", "ai_inbox_runs"):
            cur.execute(f"UPDATE {table} SET user_id = %s WHERE user_id IS NULL", (user_id,))
            counts[table] = cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
    counts["deleted_duplicate_emails"] = deleted_duplicates
    if any(counts.values()):
        log.info("Backfilled NULL user_id rows to user_id=%s: %s", user_id, counts)
    return counts


# --------------------------------------------------------------------------
# Emails / items queries (always scoped by user_id)
# --------------------------------------------------------------------------

def prune_old_rows(user_id, *, runs_days=0, items_days=0, emails_days=0, today=None):
    """Delete aged-out rows belonging to ``user_id`` (retention).

    A ``*_days`` of 0 disables pruning for that table:

    - ``ai_inbox_runs``: ``started_at`` older than the cutoff.
    - ``ai_inbox_items``: non-active rows with ``updated_at`` older
      than the cutoff (active items are never pruned, however old).
    - ``ai_inbox_emails``: ``processed_at`` older than the cutoff,
      except each folder's newest-UID row, which anchors the fetch
      watermark (see imap_client.fetch_new_emails).

    NULL-owner rows are never touched -- they may still be claimable
    by the auto-backfill. ``today`` is the cycle's date in the chosen
    timezone (worker passes it); cutoffs are midnight at
    ``today - days``. Returns per-table deleted counts.
    """
    if today is None:
        today = date.today()
    counts = {"ai_inbox_runs": 0, "ai_inbox_items": 0, "ai_inbox_emails": 0}
    conn = get_connection()
    cur = conn.cursor()
    try:
        if runs_days and runs_days > 0:
            cur.execute(
                "DELETE FROM ai_inbox_runs WHERE user_id = %s AND started_at < %s",
                (user_id, today - timedelta(days=runs_days)),
            )
            counts["ai_inbox_runs"] = cur.rowcount or 0
        if items_days and items_days > 0:
            cur.execute(
                "DELETE FROM ai_inbox_items WHERE user_id = %s "
                "AND status <> 'active' AND updated_at < %s",
                (user_id, today - timedelta(days=items_days)),
            )
            counts["ai_inbox_items"] = cur.rowcount or 0
        if emails_days and emails_days > 0:
            cutoff = today - timedelta(days=emails_days)
            cur.execute(
                "SELECT folder, MAX(CAST(uid AS UNSIGNED)) AS max_uid "
                "FROM ai_inbox_emails WHERE user_id = %s GROUP BY folder",
                (user_id,),
            )
            watermarks = [(r["folder"], r["max_uid"]) for r in cur.fetchall()]
            for folder, max_uid in watermarks:
                cur.execute(
                    "DELETE FROM ai_inbox_emails WHERE user_id = %s AND folder = %s "
                    "AND processed_at < %s AND CAST(uid AS UNSIGNED) < %s",
                    (user_id, folder, cutoff, max_uid),
                )
                counts["ai_inbox_emails"] += cur.rowcount or 0
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
    if any(counts.values()):
        log.info("Pruned aged-out rows for user_id=%s: %s", user_id, counts)
    return counts


def get_processed_uids(user_id, folder):
    """Get all processed email UIDs for this user and folder."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT uid FROM ai_inbox_emails WHERE user_id = %s AND folder = %s",
            (user_id, folder),
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    return {row["uid"] for row in rows}


def _normalize_priority(value, default=None):
    """Validated priority ('high'|'normal'|'low') or ``default``."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in PRIORITIES:
            return text
    return default


def _normalize_message_id(value):
    """Trimmed Message-ID (angle brackets kept), capped at 998 chars.

    Returns None for missing/blank values so the column stays NULL.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:998]


def _insert_email_cur(cur, user_id, folder, email):
    # INSERT IGNORE keeps an existing (user_id, uid, folder) row intact,
    # which is also what guarantees user_decision (written by the plugin)
    # is never changed here: a re-recorded email is ignored wholesale.
    # ``folder`` in the dict wins over the parameter so one transaction
    # can record a multi-folder batch.
    cur.execute(
        """INSERT IGNORE INTO ai_inbox_emails
               (user_id, uid, folder, subject, sender, date,
                message_id, decision, reason, priority, user_decision)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            user_id,
            str(email["uid"]),
            email.get("folder") or folder,
            email.get("subject"),
            email.get("sender"),
            email.get("date"),
            _normalize_message_id(email.get("message_id")),
            email.get("decision"),
            email.get("reason"),
            _normalize_priority(email.get("priority")),
            email.get("user_decision"),
        ),
    )


def get_email_by_message_id(user_id, message_id):
    """Most recently processed email row for this user with this Message-ID.

    Used to recognise an email that was moved between folders (which
    assigns it a new UID): the copy keeps the original's decision.
    Returns a dict row or None. The lookup rides idx_user_message_id
    (prefix index on message_id).
    """
    normalized = _normalize_message_id(message_id)
    if normalized is None:
        return None
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT id, user_id, uid, folder, subject, sender, date,
                      message_id, decision, reason, priority, user_decision,
                      processed_at
               FROM ai_inbox_emails
               WHERE user_id = %s AND message_id = %s
               ORDER BY processed_at DESC, id DESC
               LIMIT 1""",
            (user_id, normalized),
        )
        row = cur.fetchone()
    finally:
        cur.close()
        conn.close()
    return dict(row) if row else None


def get_decided_email_examples(user_id, limit=30):
    """Latest emails the user decided on, balanced between track/skip.

    "Decided" means the plugin wrote ``user_decision`` (track|skip);
    these become few-shot examples in the triage prompt. Returns up to
    ``limit`` dicts ({sender, subject, decision}) -- tracks first, then
    skips -- splitting the limit evenly and topping up from the majority
    side when the other side has fewer.
    """
    if limit <= 0:
        return []
    conn = get_connection()
    cur = conn.cursor()
    try:
        def fetch(decision, count, exclude_ids=()):
            sql = """SELECT id, sender, subject, user_decision
                     FROM ai_inbox_emails
                     WHERE user_id = %s AND user_decision = %s"""
            params = [user_id, decision]
            if exclude_ids:
                placeholders = ", ".join(["%s"] * len(exclude_ids))
                sql += f" AND id NOT IN ({placeholders})"
                params.extend(exclude_ids)
            sql += " ORDER BY processed_at DESC, id DESC LIMIT %s"
            params.append(count)
            cur.execute(sql, params)
            return list(cur.fetchall())

        per_side = max(1, limit // 2)
        tracks = fetch("track", per_side)
        skips = fetch("skip", per_side)
        chosen = tracks + skips
        if len(chosen) < limit:
            seen = {row["id"] for row in chosen}
            # Top up from whichever side still has undecided-by-us rows,
            # preferring the longer side's next-most-recent rows.
            for decision in ("track", "skip"):
                if len(chosen) >= limit:
                    break
                extra = fetch(decision, limit - len(chosen), seen)
                for row in extra:
                    if len(chosen) >= limit:
                        break
                    chosen.append(row)
                    seen.add(row["id"])
        return [
            {
                "sender": row.get("sender") or "",
                "subject": row.get("subject") or "",
                "decision": row.get("user_decision"),
            }
            for row in chosen
        ]
    finally:
        cur.close()
        conn.close()


def get_active_items(user_id):
    """This user's active items only -- never another user's.

    Ordered by due_date (dated items first, soonest first; undated items
    last) rather than alphabetically by due_bucket, so the LLM prompt
    reads chronologically. Ties fall back to most-recently-updated.
    """
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT id, user_id, title, description, due_bucket, due_date, status,
                      priority, source_uid, source_folder, source_subject,
                      created_at, updated_at
               FROM ai_inbox_items
               WHERE user_id = %s AND status = 'active'
               ORDER BY due_date IS NULL ASC, due_date ASC, updated_at DESC, id ASC""",
            (user_id,),
        )
        # PyMySQL fetchall() returns () for an empty result set and a list
        # otherwise; normalise to list for a consistent return type.
        items = list(cur.fetchall())
    finally:
        cur.close()
        conn.close()
    return items


def recalculate_due_buckets(user_id, today):
    """Recompute due_bucket from due_date for this user's dated active items.

    Only rows with a due_date are touched. Undated rows keep whatever bucket
    they already have, which is exactly right for both cases that arise:

    * legacy (pre-due_date) items: their old LLM-chosen bucket is preserved
      -- we do not invent a date for them; and
    * new items created with no date: apply_actions already stored bucket
      'other' at insert/update time, so leaving them alone keeps that.

    ``updated_at`` is written back with its existing value so the
    ON UPDATE CURRENT_TIMESTAMP behaviour does not fire (the plugin sorts
    by updated_at, and a pure bucket refresh is not an item update).
    Returns the number of rows changed.
    """
    conn = get_connection()
    cur = conn.cursor()
    changed = 0
    try:
        cur.execute(
            """SELECT id, due_bucket, due_date, updated_at
               FROM ai_inbox_items
               WHERE user_id = %s AND status = 'active' AND due_date IS NOT NULL""",
            (user_id,),
        )
        rows = cur.fetchall()
        for row in rows:
            new_bucket = compute_due_bucket(row["due_date"], today)
            if new_bucket != row["due_bucket"]:
                cur.execute(
                    """UPDATE ai_inbox_items
                       SET due_bucket = %s, updated_at = %s
                       WHERE id = %s AND user_id = %s""",
                    (new_bucket, row["updated_at"], row["id"], user_id),
                )
                if cur.rowcount:
                    changed += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
    if changed:
        log.info("Recalculated due_bucket for %d item(s) of user_id=%s", changed, user_id)
    return changed


# --------------------------------------------------------------------------
# Applying LLM actions (+ recording emails) in ONE transaction
# --------------------------------------------------------------------------

def _normalize_item_id(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _INT_RE.match(value.strip()):
        return int(value.strip())
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _batch_pairs(batch_uids, default_folder, emails=()):
    """Normalise batch identifiers to a set of (folder, uid_str) pairs.

    Accepts plain UIDs (paired with ``default_folder`` -- the historic
    single-folder calling convention) and (folder, uid) tuples, and
    always unions in the pairs derived from ``emails`` themselves,
    since those emails *are* the batch. UIDs are only unique within a
    folder, so everything downstream keys on the pair.
    """
    pairs = set()
    for item in batch_uids or ():
        if isinstance(item, (tuple, list)) and len(item) == 2:
            pairs.add((str(item[0]), str(item[1])))
        else:
            pairs.add((str(default_folder), str(item)))
    for email in emails or ():
        pairs.add((str(email.get("folder") or default_folder), str(email["uid"])))
    return pairs


def _validated_source(action, batch_pairs, default_folder):
    """(source_uid, source_folder) for an action, validated against the batch.

    The action's own source_folder wins (the worker stamps it); a
    source_uid that is not in this batch's (folder, uid) pairs is
    dropped to NULL rather than pointing at an unrelated email that
    merely shares the UID in another folder.
    """
    folder = action.get("source_folder")
    if not isinstance(folder, str) or not folder.strip():
        folder = default_folder
    else:
        folder = folder.strip()
    raw = action.get("source_uid")
    if raw is None:
        return None, folder
    if (folder, str(raw)) in batch_pairs:
        return str(raw), folder
    log.warning(
        "Action source_uid %r (folder %r) is not in this batch; "
        "storing NULL instead", raw, folder,
    )
    return None, folder


def _apply_actions_cur(cur, actions, user_id, folder, valid_item_ids, batch_uids, today):
    counts = {"added": 0, "updated": 0, "cancelled": 0, "completed": 0}

    if valid_item_ids is None:
        # Fall back to this user's active items in the database. Still
        # scoped by user_id, so another user's item can never be acted on.
        cur.execute(
            "SELECT id FROM ai_inbox_items WHERE user_id = %s AND status = 'active'",
            (user_id,),
        )
        valid_item_ids = {row["id"] for row in cur.fetchall()}
    valid_ids = set()
    for raw_id in valid_item_ids:
        normalized = _normalize_item_id(raw_id)
        if normalized is not None:
            valid_ids.add(normalized)
    batch = _batch_pairs(batch_uids, folder)

    # Snapshot of this user's active items by source email, taken BEFORE
    # any action in this batch is applied. The add -> update conversion
    # below may only match these pre-existing items (e.g. inserted by
    # the plugin itself), each at most once: an item added earlier in
    # this same batch is not a duplicate target for a later add, so
    # several adds for one email create several items.
    cur.execute(
        """SELECT id, source_uid, source_folder FROM ai_inbox_items
           WHERE user_id = %s AND status = 'active' ORDER BY id ASC""",
        (user_id,),
    )
    existing_by_source = {}
    for row in cur.fetchall():
        if row["source_uid"] is not None:
            key = (row["source_folder"] or folder, str(row["source_uid"]))
            existing_by_source.setdefault(key, []).append(row["id"])
    used_existing = set()

    for action in actions or []:
        if not isinstance(action, dict):
            log.warning("Skipping invalid action (not an object): %r", action)
            continue
        op_raw = action.get("op")
        if not isinstance(op_raw, str) or not op_raw.strip():
            log.warning("Skipping invalid action (missing/blank op): %r", action)
            continue
        op = op_raw.strip().lower()
        if op not in _KNOWN_OPS:
            log.warning("Skipping invalid action (unknown op %r): %r", op_raw, action)
            continue

        if op == "none":
            # Explicit "nothing to do for this email" (validated by the
            # worker against the active items before we get here).
            log.debug("Action none: %s", action.get("reason") or "")
            continue

        if op == "add":
            title = action.get("title")
            if not isinstance(title, str) or not title.strip():
                log.warning("Skipping invalid add action (missing/empty title): %r", action)
                continue
            description = action.get("description")
            if description is not None and not isinstance(description, str):
                log.warning("Skipping invalid add action (description must be a string): %r", action)
                continue
            due_date = parse_due_date(action.get("due_date")) if "due_date" in action else None
            source_uid, source_folder = _validated_source(action, batch, folder)
            source_subject = action.get("source_subject")
            if not isinstance(source_subject, str):
                source_subject = None
            priority = _normalize_priority(action.get("priority"), "normal")

            converted = False
            if source_uid is not None:
                # The plugin may already have inserted an item for this
                # very email (it writes items itself). Treat that like
                # any other active item: an add naming that email updates
                # the pre-existing item -- but only items that existed
                # before this batch, and each at most once, so a second
                # add for the same email creates its own item instead of
                # overwriting the first add's.
                for existing_id in existing_by_source.get((source_folder, source_uid), []):
                    if existing_id in used_existing:
                        continue
                    used_existing.add(existing_id)
                    cur.execute(
                        """UPDATE ai_inbox_items
                           SET title = %s, description = %s, due_date = %s,
                               due_bucket = %s, priority = %s
                           WHERE id = %s AND user_id = %s AND status = 'active'""",
                        (
                            title.strip(),
                            description,
                            due_date,
                            compute_due_bucket(due_date, today),
                            priority,
                            existing_id,
                            user_id,
                        ),
                    )
                    if cur.rowcount:
                        counts["updated"] += 1
                        converted = True
                        break
                    # Rowcount 0: the item was cancelled/completed
                    # earlier in this batch; try the next pre-existing
                    # item for this email, if any.
            if converted:
                continue

            cur.execute(
                """INSERT INTO ai_inbox_items
                       (user_id, title, description, due_bucket, due_date, status,
                        priority, source_uid, source_folder, source_subject)
                   VALUES (%s, %s, %s, %s, %s, 'active', %s, %s, %s, %s)""",
                (
                    user_id,
                    title.strip(),
                    description,
                    compute_due_bucket(due_date, today),
                    due_date,
                    priority,
                    source_uid,
                    source_folder,
                    source_subject,
                ),
            )
            counts["added"] += 1
            continue

        # update / cancel / complete all act on an existing item, which must
        # be one of the active items sent to the LLM in this prompt.
        item_id = _normalize_item_id(action.get("item_id"))
        if item_id is None or item_id not in valid_ids:
            log.warning(
                "Skipping invalid %s action (item_id %r was not one of the "
                "active items sent in this prompt): %r",
                op, action.get("item_id"), action,
            )
            continue

        if op == "cancel":
            cur.execute(
                "UPDATE ai_inbox_items SET status = 'cancelled' "
                "WHERE id = %s AND user_id = %s AND status = 'active'",
                (item_id, user_id),
            )
            if cur.rowcount:
                counts["cancelled"] += 1
            continue

        if op == "complete":
            cur.execute(
                "UPDATE ai_inbox_items SET status = 'completed' "
                "WHERE id = %s AND user_id = %s AND status = 'active'",
                (item_id, user_id),
            )
            if cur.rowcount:
                counts["completed"] += 1
            continue

        # update: change only the fields that were provided. In particular
        # a missing due_date leaves the stored date (and, for legacy undated
        # items, the stored bucket) alone, while an explicitly provided
        # due_date -- including null/invalid, i.e. None -- resets both.
        assignments = []
        params = []
        skip_action = False

        if "title" in action:
            title = action.get("title")
            if not isinstance(title, str) or not title.strip():
                log.warning(
                    "Skipping invalid update action (title provided but "
                    "missing/empty): %r", action,
                )
                skip_action = True
            else:
                assignments.append("title = %s")
                params.append(title.strip())
        if not skip_action and "description" in action:
            description = action.get("description")
            if description is not None and not isinstance(description, str):
                log.warning(
                    "Skipping invalid update action (description must be a "
                    "string or null): %r", action,
                )
                skip_action = True
            else:
                assignments.append("description = %s")
                params.append(description)
        if not skip_action and "due_date" in action:
            due_date = parse_due_date(action.get("due_date"))
            assignments.append("due_date = %s")
            params.append(due_date)
            assignments.append("due_bucket = %s")
            params.append(compute_due_bucket(due_date, today))
        if not skip_action and "priority" in action:
            priority = _normalize_priority(action.get("priority"))
            if priority is None:
                # Ignore just this field rather than dropping the whole
                # update: a near-miss priority word shouldn't lose a
                # legitimate title/date change. (The worker stamps a
                # validated priority from the triage decision anyway.)
                log.warning(
                    "Ignoring invalid priority %r in update action for "
                    "item_id %s; keeping the stored priority",
                    action.get("priority"), item_id,
                )
            else:
                assignments.append("priority = %s")
                params.append(priority)

        if skip_action:
            continue
        if not assignments:
            log.warning(
                "Skipping invalid update action (no updatable fields "
                "provided): %r", action,
            )
            continue

        cur.execute(
            f"UPDATE ai_inbox_items SET {', '.join(assignments)} "
            "WHERE id = %s AND user_id = %s AND status = 'active'",
            (*params, item_id, user_id),
        )
        if cur.rowcount:
            counts["updated"] += 1

    return counts


def apply_actions_and_record_emails(actions, emails, user_id, folder,
                                    valid_item_ids=None, batch_uids=None, today=None):
    """Apply actions and record emails as processed, in ONE transaction.

    Invalid actions are skipped and logged (see _apply_actions_cur); a
    database error anywhere rolls back both the actions and the email
    records, so the batch is retried next cycle with no duplicates and no
    losses. ``emails`` is an iterable of email dicts (uid/subject/sender/
    date, plus optional folder/message_id/decision/reason/priority/
    user_decision) from this batch; each email's own ``folder`` wins
    over the ``folder`` parameter so a multi-folder batch records in
    this one transaction. ``batch_uids`` may be plain UIDs or
    (folder, uid) pairs.
    """
    if today is None:
        from due_dates import today_in_timezone

        today = today_in_timezone()
    emails = list(emails or [])
    # (folder, uid) pairs for source validation: the caller's batch_uids
    # (plain UIDs or pairs) unioned with the pairs from the emails
    # themselves -- those emails are the batch.
    batch_uids = _batch_pairs(batch_uids, folder, emails)

    conn = get_connection()
    cur = conn.cursor()
    try:
        counts = _apply_actions_cur(
            cur, actions, user_id, folder, valid_item_ids, batch_uids, today
        )
        for email in emails:
            _insert_email_cur(cur, user_id, folder, email)
        conn.commit()
        return counts
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


# --------------------------------------------------------------------------
# Runs
# --------------------------------------------------------------------------

def start_run(user_id):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO ai_inbox_runs (user_id, started_at) VALUES (%s, NOW())",
            (user_id,),
        )
        run_id = cur.lastrowid
        conn.commit()
        return run_id
    finally:
        cur.close()
        conn.close()


# ai_inbox_runs.error is TEXT (64KB); keep stored errors well under that
# even when an exception message embeds a whole IMAP response.
_MAX_RUN_ERROR_CHARS = 8000


def finish_run(run_id, emails_processed, counts, error=None, *, user_id):
    if error:
        error = str(error)
        if len(error) > _MAX_RUN_ERROR_CHARS:
            error = error[:_MAX_RUN_ERROR_CHARS] + " [truncated]"
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """UPDATE ai_inbox_runs SET finished_at = NOW(), emails_processed = %s,
                   items_added = %s, items_updated = %s, items_cancelled = %s,
                   items_completed = %s, error = %s
               WHERE id = %s AND user_id = %s""",
            (
                emails_processed,
                counts.get("added", 0),
                counts.get("updated", 0),
                counts.get("cancelled", 0),
                counts.get("completed", 0),
                error,
                run_id,
                user_id,
            ),
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()
