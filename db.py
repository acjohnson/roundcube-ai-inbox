import logging
from datetime import datetime, timezone

import pymysql
import pymysql.cursors

from config import Config

log = logging.getLogger(__name__)


def get_connection():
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


def init_db():
    """Create tables if they don't exist."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_inbox_emails (
            id INT AUTO_INCREMENT PRIMARY KEY,
            uid VARCHAR(255) NOT NULL,
            folder VARCHAR(255) NOT NULL DEFAULT 'INBOX',
            subject TEXT,
            sender TEXT,
            date DATETIME,
            processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_uid_folder (uid, folder)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_inbox_items (
            id INT AUTO_INCREMENT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT,
            due_bucket VARCHAR(50) NOT NULL DEFAULT 'other',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            source_uid VARCHAR(255),
            source_folder VARCHAR(255) DEFAULT 'INBOX',
            source_subject TEXT,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_inbox_runs (
            id INT AUTO_INCREMENT PRIMARY KEY,
            started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at DATETIME,
            emails_processed INT DEFAULT 0,
            items_added INT DEFAULT 0,
            items_updated INT DEFAULT 0,
            items_cancelled INT DEFAULT 0,
            items_completed INT DEFAULT 0,
            error TEXT
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """)
    # Migration: add source_folder to existing ai_inbox_items table
    cur.execute(
        "SELECT COUNT(*) AS cnt FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'ai_inbox_items' AND COLUMN_NAME = 'source_folder'",
        (Config.DB_NAME,),
    )
    row = cur.fetchone()
    if row and row["cnt"] == 0:
        cur.execute(
            "ALTER TABLE ai_inbox_items ADD COLUMN source_folder VARCHAR(255) DEFAULT 'INBOX' "
            "AFTER source_uid"
        )
        log.info("Migration: added source_folder column to ai_inbox_items")

    conn.commit()
    cur.close()
    conn.close()
    log.info("Database initialized")


def get_processed_uids(folder):
    """Get all processed email UIDs for the given folder."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT uid FROM ai_inbox_emails WHERE folder = %s", (folder,))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return {row["uid"] for row in rows}


def record_email(uid, folder, subject, sender, date):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """INSERT IGNORE INTO ai_inbox_emails (uid, folder, subject, sender, date)
           VALUES (%s, %s, %s, %s, %s)""",
        (uid, folder, subject, sender, date),
    )
    conn.commit()
    cur.close()
    conn.close()


def get_active_items():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, title, description, due_bucket, status, source_uid, source_folder, source_subject "
        "FROM ai_inbox_items WHERE status = 'active' ORDER BY due_bucket, updated_at DESC"
    )
    items = cur.fetchall()
    cur.close()
    conn.close()
    return items


def apply_actions(actions):
    """Apply LLM-recommended actions to the items table. Returns counts."""
    counts = {"added": 0, "updated": 0, "cancelled": 0, "completed": 0}
    conn = get_connection()
    cur = conn.cursor()
    now = datetime.now(timezone.utc)

    for action in actions:
        op = action.get("op", "").lower()

        if op == "add":
            cur.execute(
                """INSERT INTO ai_inbox_items (title, description, due_bucket, status, source_uid, source_folder, source_subject)
                   VALUES (%s, %s, %s, 'active', %s, %s, %s)""",
                (
                    action.get("title", ""),
                    action.get("description"),
                    action.get("due_bucket", "other"),
                    action.get("source_uid"),
                    action.get("source_folder", "INBOX"),
                    action.get("source_subject"),
                ),
            )
            counts["added"] += 1

        elif op == "update":
            item_id = action.get("item_id")
            if item_id:
                cur.execute(
                    """UPDATE ai_inbox_items SET title=%s, description=%s, due_bucket=%s
                       WHERE id=%s""",
                    (
                        action.get("title"),
                        action.get("description"),
                        action.get("due_bucket"),
                        item_id,
                    ),
                )
                counts["updated"] += 1

        elif op == "cancel":
            item_id = action.get("item_id")
            if item_id:
                cur.execute(
                    "UPDATE ai_inbox_items SET status='cancelled' WHERE id=%s",
                    (item_id,),
                )
                counts["cancelled"] += 1

        elif op == "complete":
            item_id = action.get("item_id")
            if item_id:
                cur.execute(
                    "UPDATE ai_inbox_items SET status='completed' WHERE id=%s",
                    (item_id,),
                )
                counts["completed"] += 1

    conn.commit()
    cur.close()
    conn.close()
    return counts


def start_run():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO ai_inbox_runs (started_at) VALUES (NOW())")
    run_id = cur.lastrowid
    conn.commit()
    cur.close()
    conn.close()
    return run_id


def finish_run(run_id, emails_processed, counts, error=None):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """UPDATE ai_inbox_runs SET finished_at=NOW(), emails_processed=%s,
           items_added=%s, items_updated=%s, items_cancelled=%s, items_completed=%s, error=%s
           WHERE id=%s""",
        (
            emails_processed,
            counts.get("added", 0),
            counts.get("updated", 0),
            counts.get("cancelled", 0),
            counts.get("completed", 0),
            error,
            run_id,
        ),
    )
    conn.commit()
    cur.close()
    conn.close()


def get_last_run_info():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT finished_at, emails_processed, error FROM ai_inbox_runs ORDER BY started_at DESC LIMIT 1"
    )
    row = cur.fetchone()
    cur.close()
    conn.close()
    return row
