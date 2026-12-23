import logging
import signal
import sys
import time

import db
import imap_client
import llm_client
from config import Config
from due_dates import today_in_timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("ai-inbox")

_shutdown = False


def _handle_signal(signum, frame):
    global _shutdown
    log.info("Received signal %d, shutting down...", signum)
    _shutdown = True


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def run_once():
    """Execute one processing cycle for this worker's mailbox/user."""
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
        # "Today" is fixed for this cycle (configured timezone) and used
        # consistently for bucket recalculation, the LLM prompt, and the
        # buckets of any actions applied below. A cycle crossing midnight
        # is corrected by next cycle's recalculation.
        today = today_in_timezone(Config.TIMEZONE)

        # Opt-in backfill of pre-ownership NULL rows (see README). Off by
        # default; idempotent when on.
        if Config.BACKFILL_NULL_USER_ROWS:
            db.claim_null_user_rows(user_id)

        # Refresh due buckets every cycle: before the "no emails" / "no new
        # emails" early returns below, and before IMAP/LLM calls that might
        # fail, so "today"/"tomorrow" never go stale.
        db.recalculate_due_buckets(user_id, today)

        since_date = imap_client.get_lookback_date()

        # Fetch oldest unprocessed emails first (worker passes this user's
        # processed UIDs so a backlog drains over several runs).
        log.info("Fetching emails since %s for user_id=%s", since_date, user_id)
        processed_uids = db.get_processed_uids(user_id, Config.IMAP_FOLDER)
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
        actions = llm_client.call_llm(current_items, new_emails, today=today)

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
    log.info("  IMAP: %s@%s:%d/%s", Config.IMAP_USER, Config.IMAP_HOST, Config.IMAP_PORT, Config.IMAP_FOLDER)
    log.info("  Roundcube user: %s (mail_host=%r, db_prefix=%r)",
             Config.ROUNDCUBE_USER, Config.ROUNDCUBE_MAIL_HOST, Config.ROUNDCUBE_DB_PREFIX)
    log.info("  LLM: %s (model=%s)", Config.LLM_API_URL, Config.LLM_MODEL)
    log.info("  DB: %s@%s:%d/%s", Config.DB_USER, Config.DB_HOST, Config.DB_PORT, Config.DB_NAME)
    log.info("  Timezone: %s, backfill NULL user rows: %s",
             Config.TIMEZONE, Config.BACKFILL_NULL_USER_ROWS)
    log.info("  Poll interval: %ds, Lookback: %d days", Config.POLL_INTERVAL, Config.LOOKBACK_DAYS)

    db.init_db()

    while not _shutdown:
        start = time.time()
        run_once()
        elapsed = time.time() - start
        remaining = max(0, Config.POLL_INTERVAL - elapsed)
        log.info("Cycle complete in %.1fs. Next run in %.0fs", elapsed, remaining)

        # Sleep in small increments so we can respond to signals
        slept = 0
        while slept < remaining and not _shutdown:
            time.sleep(min(5, remaining - slept))
            slept += 5

    log.info("AI Inbox worker stopped")


if __name__ == "__main__":
    main()
