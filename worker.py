import logging
import signal
import sys
import time
from datetime import datetime, timezone

import db
import imap_client
import llm_client
from config import Config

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
    """Execute one processing cycle."""
    run_id = db.start_run()
    emails_processed = 0
    counts = {"added": 0, "updated": 0, "cancelled": 0, "completed": 0}
    error = None

    try:
        since_date = imap_client.get_lookback_date()

        # Fetch emails from lookback window
        log.info("Fetching emails since %s", since_date)
        emails = imap_client.fetch_new_emails(since_date)

        if not emails:
            log.info("No new emails to process")
            db.finish_run(run_id, 0, counts)
            return

        # Filter out already-processed emails
        processed_uids = db.get_processed_uids(Config.IMAP_FOLDER)
        new_emails = []
        for email in emails:
            if email["uid"] in processed_uids:
                continue
            new_emails.append(email)
            db.record_email(
                uid=email["uid"],
                folder=Config.IMAP_FOLDER,
                subject=email["subject"],
                sender=email["sender"],
                date=email["date"],
            )
            emails_processed += 1

        if not new_emails:
            log.info("All emails already processed")
            db.finish_run(run_id, 0, counts)
            return

        log.info("Processing %d new emails", len(new_emails))

        # Get current state
        current_items = db.get_active_items()

        # Call LLM
        actions = llm_client.call_llm(current_items, new_emails)

        # Enrich add actions with source_folder (LLM doesn't know IMAP folder names)
        if actions:
            for action in actions:
                if action.get("op", "").lower() == "add" and not action.get("source_folder"):
                    action["source_folder"] = Config.IMAP_FOLDER

        # Apply actions
        if actions:
            counts = db.apply_actions(actions)
            log.info(
                "Applied: +%d added, %d updated, %d cancelled, %d completed",
                counts["added"],
                counts["updated"],
                counts["cancelled"],
                counts["completed"],
            )

        db.finish_run(run_id, emails_processed, counts)

    except Exception as e:
        error = str(e)
        log.exception("Error during processing cycle")
        db.finish_run(run_id, emails_processed, counts, error=error)


def main():
    log.info("AI Inbox worker starting")
    log.info("  IMAP: %s@%s:%d/%s", Config.IMAP_USER, Config.IMAP_HOST, Config.IMAP_PORT, Config.IMAP_FOLDER)
    log.info("  LLM: %s (model=%s)", Config.LLM_API_URL, Config.LLM_MODEL)
    log.info("  DB: %s@%s:%d/%s", Config.DB_USER, Config.DB_HOST, Config.DB_PORT, Config.DB_NAME)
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
