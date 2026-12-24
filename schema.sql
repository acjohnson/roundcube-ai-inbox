-- AI Inbox schema for MariaDB/MySQL
-- Applied automatically by the worker on startup (db.init_db), which also
-- migrates pre-existing tables in place (adds user_id/due_date/source_folder,
-- the per-email decision columns message_id/decision/reason/priority/
-- user_decision and items.priority, swaps the ai_inbox_emails unique key
-- to (user_id, uid, folder), adds indexes).
-- This file mirrors db.init_db()'s CREATE TABLE statements for a fresh
-- install / manual reference. CREATE TABLE IF NOT EXISTS alone does not
-- migrate an existing table -- running the worker does.

CREATE TABLE IF NOT EXISTS ai_inbox_emails (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT UNSIGNED NULL,
    uid VARCHAR(255) NOT NULL,
    folder VARCHAR(255) NOT NULL DEFAULT 'INBOX',
    subject TEXT,
    sender TEXT,
    date DATETIME,
    processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    message_id VARCHAR(998) NULL,
    decision VARCHAR(20) NULL,
    reason TEXT NULL,
    priority VARCHAR(10) NULL,
    user_decision VARCHAR(10) NULL,
    UNIQUE KEY uq_user_uid_folder (user_id, uid, folder),
    KEY idx_user_message_id (user_id, message_id(191))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
    priority VARCHAR(10) NOT NULL DEFAULT 'normal',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_user_status (user_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
