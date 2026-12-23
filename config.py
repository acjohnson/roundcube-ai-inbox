import os


def _env_bool(value, default=False):
    if value is None:
        return default
    return value.strip().lower() in ("true", "1", "yes", "on")


class Config:
    # IMAP
    IMAP_HOST = os.environ.get("IMAP_HOST", "localhost")
    IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))
    IMAP_USER = os.environ.get("IMAP_USER", "")
    IMAP_PASSWORD = os.environ.get("IMAP_PASSWORD", "")
    IMAP_FOLDER = os.environ.get("IMAP_FOLDER", "INBOX")
    IMAP_USE_SSL = os.environ.get("IMAP_USE_SSL", "true").lower() == "true"

    # LLM
    LLM_API_URL = os.environ.get("LLM_API_URL", "https://llm.example.com/qwen/v1")
    LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
    LLM_MODEL = os.environ.get("LLM_MODEL", "qwen")
    LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "600"))
    LLM_MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "4096"))
    LLM_TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.1"))
    LLM_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "3"))
    LLM_RETRY_DELAY = int(os.environ.get("LLM_RETRY_DELAY", "15"))  # base seconds, doubles each retry

    # Database (MariaDB/MySQL)
    DB_HOST = os.environ.get("DB_HOST", "mysql")
    DB_PORT = int(os.environ.get("DB_PORT", "3306"))
    DB_NAME = os.environ.get("DB_NAME", "roundcubemail")
    DB_USER = os.environ.get("DB_USER", "roundcube")
    DB_PASSWORD = os.environ.get("DB_PASSWORD", "")

    # Roundcube user ownership. This worker serves exactly one mailbox;
    # user_id is resolved from Roundcube's `users` table in the same DB.
    # ROUNDCUBE_USER defaults to IMAP_USER when unset/empty.
    ROUNDCUBE_USER = os.environ.get("ROUNDCUBE_USER") or IMAP_USER
    # Optional extra match on users.mail_host (for deployments where the
    # same username exists for several mail hosts).
    ROUNDCUBE_MAIL_HOST = os.environ.get("ROUNDCUBE_MAIL_HOST", "")
    # Optional prefix for the `users` table ONLY (ai_inbox_* tables are
    # always unprefixed). E.g. "rc_" if Roundcube is installed with a prefix.
    ROUNDCUBE_DB_PREFIX = os.environ.get("ROUNDCUBE_DB_PREFIX", "")
    # Opt-in one-off backfill: assign pre-existing rows whose user_id IS NULL
    # (written before user ownership existed) to this worker's resolved user.
    # Only safe if this worker's mailbox was the only writer to the database;
    # see README "Upgrading". Default off.
    BACKFILL_NULL_USER_ROWS = _env_bool(os.environ.get("BACKFILL_NULL_USER_ROWS"), default=False)

    # What "today" means for due dates / due buckets (IANA name, e.g.
    # "America/Chicago"). Default UTC.
    TIMEZONE = os.environ.get("TIMEZONE", "UTC") or "UTC"

    # Processing
    # First-run baseline window only; after a user has processed mail the
    # fetch is by UID baseline regardless of age (see imap_client).
    LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "7"))
    POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "900"))  # seconds (15 min)
    MAX_EMAILS_PER_RUN = int(os.environ.get("MAX_EMAILS_PER_RUN", "50"))
    MAX_EMAIL_CHARS = int(os.environ.get("MAX_EMAIL_CHARS", "3000"))  # per email truncation
