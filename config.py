import os


def _env_backfill_mode(value):
    """Normalise BACKFILL_NULL_USER_ROWS to "auto"|"true"|"false".

    Default (unset/empty) is "auto". The historic boolean spellings keep
    their meaning: true/1/yes/on -> "true", false/0/no/off -> "false".
    """
    if value is None:
        return "auto"
    mode = value.strip().lower()
    if mode in ("", "auto"):
        return "auto"
    if mode in ("true", "1", "yes", "on"):
        return "true"
    if mode in ("false", "0", "no", "off"):
        return "false"
    raise ValueError(
        f"Invalid BACKFILL_NULL_USER_ROWS {value!r}: expected 'auto', 'true' or 'false'"
    )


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

    # Build identification, baked into the Docker image at build time
    # (Dockerfile ARG BUILD_COMMIT; Makefile/CI pass the git SHA) and
    # logged at startup so a running pod's version is identifiable from
    # its logs. A runtime env var of the same name overrides the baked
    # value. Empty for source runs (worker then falls back to git).
    BUILD_COMMIT = os.environ.get("BUILD_COMMIT", "")

    # Retention / pruning of aged-out rows for this worker's user,
    # run once per day (see worker.run_once / db.prune_old_rows). Each
    # is a number of days; 0 disables pruning for that table.
    # - Runs are pure history: pruned aggressively.
    # - Items: only non-active (completed/cancelled) rows are pruned;
    #   active items are never touched, however old.
    # - Processed emails: rows older than this are pruned except each
    #   folder's newest-UID row, which preserves the fetch watermark.
    # NULL-owner (unclaimed) rows are never pruned.
    RUNS_RETENTION_DAYS = max(0, int(os.environ.get("RUNS_RETENTION_DAYS", "90")))
    ITEMS_RETENTION_DAYS = max(0, int(os.environ.get("ITEMS_RETENTION_DAYS", "365")))
    EMAILS_RETENTION_DAYS = max(0, int(os.environ.get("EMAILS_RETENTION_DAYS", "365")))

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
    # Backfill of pre-ownership rows whose user_id IS NULL (written before
    # user ownership existed). Default "auto": claim them for the resolved
    # user only when that is provably safe (single Roundcube user, or the
    # stored INBOX email headers match this mailbox — see worker.py).
    # "true" claims unconditionally (only safe if this worker's mailbox was
    # the only writer to the database); "false" never claims. Default auto.
    BACKFILL_NULL_USER_ROWS = _env_backfill_mode(os.environ.get("BACKFILL_NULL_USER_ROWS"))

    # Explicit timezone override (IANA name, e.g. "America/Chicago"). Empty
    # means NOT explicitly set: the worker then uses the resolved user's
    # Roundcube preferences (ai_inbox_timezone, then timezone unless
    # "auto"), falling back to UTC. See due_dates.choose_timezone.
    TIMEZONE = os.environ.get("TIMEZONE", "").strip()

    # Processing
    # First-run baseline window only; after a user has processed mail the
    # fetch is by UID watermark (new arrivals) regardless of age
    # (see imap_client).
    LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "7"))
    POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "900"))  # seconds (15 min)
    MAX_EMAILS_PER_RUN = int(os.environ.get("MAX_EMAILS_PER_RUN", "50"))
    MAX_EMAIL_CHARS = int(os.environ.get("MAX_EMAIL_CHARS", "3000"))  # per email truncation
    # Triage pass: emails per LLM call, and body characters shown per
    # email in the triage prompt (reconcile still gets MAX_EMAIL_CHARS).
    TRIAGE_BATCH_SIZE = max(1, int(os.environ.get("TRIAGE_BATCH_SIZE", "10")))
    TRIAGE_BODY_CHARS = max(0, int(os.environ.get("TRIAGE_BODY_CHARS", "1500")))
