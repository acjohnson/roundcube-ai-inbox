-- AI Inbox schema for MariaDB/MySQL
-- Applied automatically by the worker on startup (db.init_db)
-- This file is for reference / manual application if needed.

CREATE TABLE IF NOT EXISTS ai_inbox_emails (
    id INT AUTO_INCREMENT PRIMARY KEY,
    uid VARCHAR(255) NOT NULL,
    folder VARCHAR(255) NOT NULL DEFAULT 'INBOX',
    subject TEXT,
    sender TEXT,
    date DATETIME,
    body_preview TEXT,
    processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_uid_folder (uid, folder)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ai_inbox_items (
    id INT AUTO_INCREMENT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    due_bucket VARCHAR(50) NOT NULL DEFAULT 'other',
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    source_uid VARCHAR(255),
    source_subject TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
