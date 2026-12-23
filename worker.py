import logging
import signal
import subprocess
import sys
import time

import db
import imap_client
import llm_client
from config import Config
from due_dates import choose_timezone, today_in_timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("ai-inbox")

_shutdown = False
_last_timezone_choice = None  # (tz_name, source) last logged
_last_auto_claim_skip_reason = None  # last auto-backfill skip reason logged
_last_prune_date = None  # date retention pruning last ran (per worker process)


def _build_id():
    """Short commit hash (or version string) identifying this build.

    BUILD_COMMIT is baked into the Docker image at build time
    (Dockerfile ARG; Makefile/CI pass the git SHA) -- a full SHA is
    shown shortened to 12 chars. For source runs from a checkout, falls
    back to ``git rev-parse --short HEAD``; otherwise "unknown" (the
    slim image has no git CLI, by design).
    """
    raw = (getattr(Config, "BUILD_COMMIT", "") or "").strip()
    if raw:
        if len(raw) > 12 and all(c in "0123456789abcdef" for c in raw.lower()):
            return raw[:12]
        return raw
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _handle_signal(signum, frame):
    global _shutdown
    log.info("Received signal %d, shutting down...", signum)
    _shutdown = True


def _sleep_interruptible(seconds):
    slept = 0
    while slept < seconds and not _shutdown:
        chunk = min(5, seconds - slept)
        time.sleep(chunk)
        slept += chunk


def _init_db_with_retry(max_attempts=12, initial_delay=5):
    """Run db.init_db(), retrying transient failures (e.g. MariaDB not up
    yet when the container starts) instead of crashing out immediately.
    Raises after max_attempts so a persistent error still fails loudly
    (the container restart policy then restarts the worker)."""
    delay = initial_delay
    for attempt in range(1, max_attempts + 1):
        try:
            db.init_db()
            return
        except Exception:
            if attempt >= max_attempts or _shutdown:
                raise
            log.exception("Database initialisation failed (attempt %d/%d); "
                          "retrying in %ss...", attempt, max_attempts, delay)
            _sleep_interruptible(delay)
            delay = min(delay * 2, 60)


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def _resolve_timezone(user_id):
    """Choose this cycle's timezone for the resolved user.

    Order: explicit TIMEZONE env var (invalid values raise — an operator
    error), else the user's Roundcube preferences (ai_inbox_timezone,
    then timezone unless "auto"), else UTC. Logs name+source only when
    the choice changes.
    """
    global _last_timezone_choice
    explicit = (Config.TIMEZONE or "").strip() if isinstance(
        Config.TIMEZONE, str) else Config.TIMEZONE
    preferences = {} if explicit else db.get_user_preferences(user_id)
    tz_name, source = choose_timezone(explicit or None, preferences)
    choice = (tz_name, source)
    if choice != _last_timezone_choice:
        log.info("Using timezone %s (source: %s)", tz_name, source)
        _last_timezone_choice = choice
    return tz_name


def _backfill_mode():
    """Normalised BACKFILL_NULL_USER_ROWS: "auto" | "true" | "false".

    Accepts the config string (default "auto") and, for backwards
    compatibility with programmatic callers/tests, plain booleans.
    """
    raw = getattr(Config, "BACKFILL_NULL_USER_ROWS", "auto")
    if raw is True:
        return "true"
    if raw is False or raw is None:
        return "false" if raw is False else "auto"
    if isinstance(raw, str):
        mode = raw.strip().lower()
        if mode in ("", "auto"):
            return "auto"
        if mode in ("true", "1", "yes", "on"):
            return "true"
        if mode in ("false", "0", "no", "off"):
            return "false"
    raise ValueError(
        f"Invalid BACKFILL_NULL_USER_ROWS {raw!r}: expected 'auto', 'true' or 'false'"
    )


def _header_text(value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _log_auto_claim_skip(reason, detail, user_id):
    """Log an auto-backfill skip once per distinct reason (per process)."""
    global _last_auto_claim_skip_reason
    if reason == _last_auto_claim_skip_reason:
        return
    _last_auto_claim_skip_reason = reason
    log.warning(
        "Automatic backfill will not claim NULL-owner rows for user_id=%s: %s. "
        "They remain unowned (invisible in the plugin's per-user mode). "
        "To claim them for this user anyway set BACKFILL_NULL_USER_ROWS=true; "
        "to disable automatic backfill set BACKFILL_NULL_USER_ROWS=false.",
        user_id, detail,
    )


def _maybe_claim_null_user_rows(user_id):
    """Handle BACKFILL_NULL_USER_ROWS for this cycle, before processed
    UIDs are read. See README \"Upgrading\".

    - "false": never claim.
    - "true": claim unconditionally.
    - "auto" (default): claim only if Roundcube has exactly one user, or
      the NULL-owner ai_inbox_emails for IMAP_FOLDER provably belong to
      this mailbox (at least one subject/sender match, no mismatches;
      deleted UIDs and rows with both subject and sender empty count as
      neither; NULL rows in any other folder block claiming). If the
      IMAP header check itself fails, raise so the run fails and retries
      rather than processing mail without the claim.
    With no NULL-owner rows this is a single indexed count query.
    """
    global _last_auto_claim_skip_reason
    mode = _backfill_mode()
    if mode == "false":
        return
    if mode == "true":
        db.claim_null_user_rows(user_id)
        _last_auto_claim_skip_reason = None
        return

    counts = db.null_user_row_counts()
    if not any(counts.values()):
        _last_auto_claim_skip_reason = None
        return

    if db.count_roundcube_users() == 1:
        db.claim_null_user_rows(user_id)
        _last_auto_claim_skip_reason = None
        log.info("Automatic backfill: claimed NULL-owner rows for user_id=%s "
                 "(Roundcube has exactly one user)", user_id)
        return

    folders = db.null_owner_email_folders()
    other_folders = sorted(f for f in folders if f != Config.IMAP_FOLDER)
    if other_folders:
        _log_auto_claim_skip(
            "other-folder",
            f"NULL-owner ai_inbox_emails also exist for folder(s) "
            f"{', '.join(other_folders)}, not only {Config.IMAP_FOLDER!r}",
            user_id,
        )
        return

    rows = db.get_null_owner_emails(Config.IMAP_FOLDER)
    comparable = [
        row for row in rows
        if _header_text(row.get("subject")) or _header_text(row.get("sender"))
    ]
    if not comparable:
        _log_auto_claim_skip(
            "no-comparable",
            f"no NULL-owner emails in {Config.IMAP_FOLDER!r} have a subject "
            f"or sender to compare with this mailbox",
            user_id,
        )
        return

    # Headers only, batched, readonly: does not mark mail as read. Any
    # IMAP failure propagates and fails the run (retry next cycle).
    headers = imap_client.fetch_email_headers(
        [row["uid"] for row in comparable])
    rows_by_uid = {}
    for row in comparable:
        rows_by_uid.setdefault(str(row["uid"]), []).append(row)

    matches = 0
    mismatches = 0
    for uid, stored_rows in rows_by_uid.items():
        header = headers.get(uid)
        if header is None:
            continue  # deleted from the mailbox: counts as neither
        for stored in stored_rows:
            if (_header_text(stored.get("subject")) == _header_text(header.get("subject"))
                    and _header_text(stored.get("sender")) == _header_text(header.get("sender"))):
                matches += 1
            else:
                mismatches += 1
                log.debug("Auto-backfill mailbox check: UID %s headers do not "
                          "match the stored NULL-owner row", uid)

    if matches and not mismatches:
        db.claim_null_user_rows(user_id)
        _last_auto_claim_skip_reason = None
        log.info("Automatic backfill: claimed NULL-owner rows for user_id=%s "
                 "(%d stored email header(s) match this mailbox, 0 mismatches)",
                 user_id, matches)
        return

    if mismatches:
        _log_auto_claim_skip(
            "mismatch",
            f"this mailbox's email headers do not match the stored NULL-owner "
            f"emails ({matches} match(es), {mismatches} mismatch(es) on "
            f"subject/sender in {Config.IMAP_FOLDER!r})",
            user_id,
        )
    else:
        _log_auto_claim_skip(
            "no-match",
            f"no stored NULL-owner email in {Config.IMAP_FOLDER!r} matches this "
            f"mailbox (all compared UIDs are gone from the mailbox)",
            user_id,
        )


def run_once():
    """Execute one processing cycle for this worker's mailbox/user."""
    global _last_prune_date
    # Resolve ownership first. If the Roundcube user does not exist yet
    # (created at first login) or is ambiguous, do not guess and do not
    # process any mail -- try again next cycle. No run row is written,
    # because a run cannot be attributed to a user.
    try:
        user_id = db.resolve_roundcube_user_id()
    except Exception:
        log.exception(
            "Failed to resolve Roundcube user %r (ROUNDCUBE_USER); "
            "skipping this cycle and retrying next cycle",
            Config.ROUNDCUBE_USER,
        )
        return
    if user_id is None:
        log.error(
            "Skipping cycle: no unambiguous Roundcube user for %r; will retry next cycle",
            Config.ROUNDCUBE_USER,
        )
        return

    run_id = db.start_run(user_id)
    emails_processed = 0
    counts = {"added": 0, "updated": 0, "cancelled": 0, "completed": 0}
    error = None

    try:
        # "Today" is fixed for this cycle in the chosen timezone (explicit
        # TIMEZONE, else this user's Roundcube preference, else UTC) and
        # used consistently for bucket recalculation, the LLM prompt, and
        # the buckets of any actions applied below. A cycle crossing
        # midnight is corrected by next cycle's recalculation. An invalid
        # explicit TIMEZONE raises here and fails the run.
        timezone_name = _resolve_timezone(user_id)
        today = today_in_timezone(timezone_name)

        # Backfill of pre-ownership NULL rows (auto by default; see
        # _maybe_claim_null_user_rows). Must run before processed UIDs
        # are read below so claimed emails are not processed again. If
        # the auto IMAP check fails, this raises and the run is recorded
        # failed (mail is retried next cycle, unprocessed).
        _maybe_claim_null_user_rows(user_id)

        # Daily retention pruning (best-effort housekeeping): runs once
        # per day, scoped to this user. A failure is logged and retried
        # tomorrow -- it must never block mail processing, so it is
        # caught here rather than failing the run like claim errors do.
        if today != _last_prune_date and (
            Config.RUNS_RETENTION_DAYS
            or Config.ITEMS_RETENTION_DAYS
            or Config.EMAILS_RETENTION_DAYS
        ):
            try:
                db.prune_old_rows(
                    user_id,
                    runs_days=Config.RUNS_RETENTION_DAYS,
                    items_days=Config.ITEMS_RETENTION_DAYS,
                    emails_days=Config.EMAILS_RETENTION_DAYS,
                    today=today,
                )
            except Exception:
                log.exception(
                    "Retention prune failed for user_id=%s; will retry tomorrow", user_id
                )
            _last_prune_date = today

        # Refresh due buckets every cycle: before the "no emails" / "no new
        # emails" early returns below, and before IMAP/LLM calls that might
        # fail, so "today"/"tomorrow" never go stale.
        db.recalculate_due_buckets(user_id, today)

        since_date = imap_client.get_lookback_date(timezone_name)

        # Fetch oldest unprocessed emails first (worker passes this user's
        # processed UIDs so a backlog drains over several runs). The
        # lookback date is only the first-run baseline; after that, fetch
        # is by UID watermark -- mail newer than the newest processed UID
        # (see imap_client.fetch_new_emails).
        processed_uids = db.get_processed_uids(user_id, Config.IMAP_FOLDER)
        log.info("Fetching oldest unprocessed emails for user_id=%s "
                 "(%d already processed for %s)",
                 user_id, len(processed_uids), Config.IMAP_FOLDER)
        emails = imap_client.fetch_new_emails(since_date, exclude_uids=processed_uids)

        if not emails:
            log.info("No new emails to process")
            db.finish_run(run_id, 0, counts, user_id=user_id)
            return

        # Defensive re-filter (fetch_new_emails already excludes these).
        # Crucially, nothing is recorded as processed yet.
        new_emails = [e for e in emails if str(e["uid"]) not in processed_uids]

        if not new_emails:
            log.info("All emails already processed")
            db.finish_run(run_id, 0, counts, user_id=user_id)
            return

        log.info("Processing %d new emails", len(new_emails))

        # Current state for THIS user only.
        current_items = db.get_active_items(user_id)

        # Call LLM. Any failure (outage, invalid JSON, ...) propagates:
        # the emails below are only recorded inside the transaction that
        # also applies the actions, so they are retried next cycle.
        actions = llm_client.call_llm(current_items, new_emails, today=today,
                                      timezone_name=timezone_name)

        # Enrich add actions with source_folder (LLM doesn't know IMAP folder names)
        if actions:
            for action in actions:
                _op = action.get("op") if isinstance(action, dict) else None
                if isinstance(_op, str) and _op.lower() == "add" \
                        and not action.get("source_folder"):
                    action["source_folder"] = Config.IMAP_FOLDER

        # Apply actions and record emails in ONE transaction. A valid []
        # still records the emails as processed (success, nothing to do).
        valid_item_ids = {item["id"] for item in current_items}
        batch_uids = {str(email["uid"]) for email in new_emails}
        counts = db.apply_actions_and_record_emails(
            actions or [],
            new_emails,
            user_id,
            Config.IMAP_FOLDER,
            valid_item_ids=valid_item_ids,
            batch_uids=batch_uids,
            today=today,
        )
        emails_processed = len(new_emails)
        log.info(
            "Applied: +%d added, %d updated, %d cancelled, %d completed; "
            "%d emails recorded processed",
            counts["added"], counts["updated"], counts["cancelled"],
            counts["completed"], emails_processed,
        )

        db.finish_run(run_id, emails_processed, counts, user_id=user_id)

    except Exception as e:
        error = str(e)
        log.exception("Error during processing cycle")
        try:
            db.finish_run(run_id, emails_processed, counts, error=error, user_id=user_id)
        except Exception:
            log.exception("Failed to record failed run %s in ai_inbox_runs", run_id)


def main():
    log.info("AI Inbox worker starting")
    log.info("  Build: %s", _build_id())
    log.info("  IMAP: %s@%s:%d/%s", Config.IMAP_USER, Config.IMAP_HOST, Config.IMAP_PORT, Config.IMAP_FOLDER)
    log.info("  Roundcube user: %s (mail_host=%r, db_prefix=%r)",
             Config.ROUNDCUBE_USER, Config.ROUNDCUBE_MAIL_HOST, Config.ROUNDCUBE_DB_PREFIX)
    log.info("  LLM: %s (model=%s)", Config.LLM_API_URL, Config.LLM_MODEL)
    log.info("  DB: %s@%s:%d/%s", Config.DB_USER, Config.DB_HOST, Config.DB_PORT, Config.DB_NAME)
    log.info("  Timezone: explicit TIMEZONE=%r (else Roundcube preference, else UTC), "
             "backfill NULL user rows: %s",
             (Config.TIMEZONE or "").strip() or "<unset>",
             Config.BACKFILL_NULL_USER_ROWS)
    log.info("  Poll interval: %ds, Lookback: %d days", Config.POLL_INTERVAL, Config.LOOKBACK_DAYS)
    log.info("  Retention (days, 0=forever): runs=%d items=%d emails=%d",
             Config.RUNS_RETENTION_DAYS, Config.ITEMS_RETENTION_DAYS,
             Config.EMAILS_RETENTION_DAYS)

    _init_db_with_retry()

    while not _shutdown:
        start = time.time()
        run_once()
        elapsed = time.time() - start
        remaining = max(0, Config.POLL_INTERVAL - elapsed)
        log.info("Cycle complete in %.1fs. Next run in %.0fs", elapsed, remaining)

        # Sleep in small increments so we can respond to signals
        _sleep_interruptible(remaining)

    log.info("AI Inbox worker stopped")


if __name__ == "__main__":
    main()
