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
from inbox_settings import matched_rule, parse_settings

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
      the NULL-owner ai_inbox_emails provably belong to this mailbox:
      for every folder holding NULL-owner rows, at least one stored
      subject/sender must match this mailbox's headers for that folder
      and none may mismatch (deleted UIDs and rows with both subject
      and sender empty count as neither). If the IMAP header check for
      the default folder itself fails, raise so the run fails and
      retries rather than processing mail without the claim; a failed
      check of any other folder merely blocks claiming.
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

    # The worker may watch several folders, and NULL-owner rows may
    # exist in any of them (or in folders no longer watched). Verify
    # each folder against this mailbox's headers *for that folder*:
    # headers only, batched, readonly -- does not mark mail as read.
    # An IMAP failure checking the default folder propagates and fails
    # the run (retry next cycle); a failure checking any other folder
    # (e.g. it was deleted from the mailbox) merely blocks claiming --
    # it must not stall processing of the healthy folders forever.
    matches = 0
    mismatches = 0
    comparable_folders = 0
    folder_check_failed = False
    for folder in sorted(db.null_owner_email_folders()):
        rows = db.get_null_owner_emails(folder)
        comparable = [
            row for row in rows
            if _header_text(row.get("subject")) or _header_text(row.get("sender"))
        ]
        if not comparable:
            continue  # nothing verifiable in this folder: counts as neither
        comparable_folders += 1
        try:
            headers = imap_client.fetch_email_headers(
                [row["uid"] for row in comparable], folder=folder)
        except Exception:
            if folder == Config.IMAP_FOLDER:
                raise
            folder_check_failed = True
            log.warning("Auto-backfill: could not check NULL-owner emails "
                        "in folder %r; not claiming this cycle", folder)
            continue
        rows_by_uid = {}
        for row in comparable:
            rows_by_uid.setdefault(str(row["uid"]), []).append(row)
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
                    log.debug("Auto-backfill mailbox check: folder %r UID %s "
                              "headers do not match the stored NULL-owner row",
                              folder, uid)

    if matches and not mismatches and not folder_check_failed:
        db.claim_null_user_rows(user_id)
        _last_auto_claim_skip_reason = None
        log.info("Automatic backfill: claimed NULL-owner rows for user_id=%s "
                 "(%d stored email header(s) match this mailbox across %d "
                 "folder(s), 0 mismatches)",
                 user_id, matches, comparable_folders)
        return

    if folder_check_failed and not mismatches:
        _log_auto_claim_skip(
            "folder-check-failed",
            f"could not verify this mailbox's folder(s) holding NULL-owner "
            f"emails ({matches} match(es) elsewhere, one folder "
            f"unverifiable)",
            user_id,
        )
    elif mismatches:
        _log_auto_claim_skip(
            "mismatch",
            f"this mailbox's email headers do not match the stored NULL-owner "
            f"emails ({matches} match(es), {mismatches} mismatch(es) on "
            f"subject/sender)",
            user_id,
        )
    elif comparable_folders:
        _log_auto_claim_skip(
            "no-match",
            f"no stored NULL-owner email matches this mailbox "
            f"(all compared UIDs are gone from the mailbox)",
            user_id,
        )
    else:
        _log_auto_claim_skip(
            "no-comparable",
            f"no NULL-owner emails have a subject or sender to compare "
            f"with this mailbox",
            user_id,
        )


NO_DECISION_REASON = "The LLM gave no decision"
NO_ACTION_REASON = "The LLM gave no action"


def _load_settings(user_id):
    """This user's ai_inbox_settings preference (plugin contract), with
    documented defaults for missing/invalid keys. Corrupt preferences
    degrade to {} inside db.get_user_preferences and then to defaults
    here -- settings problems must never fail a cycle."""
    preferences = db.get_user_preferences(user_id)
    raw = preferences.get("ai_inbox_settings") if isinstance(preferences, dict) else None
    settings = parse_settings(raw, Config.IMAP_FOLDER)
    log.info(
        "Settings for user_id=%s: folders=%r alerts=%s ci=%s unsure=%s "
        "always=%d rule(s), never=%d rule(s), instructions=%s",
        user_id, settings.folders, settings.alerts, settings.ci, settings.unsure,
        len(settings.always), len(settings.never),
        "yes" if settings.instructions.strip() else "no",
    )
    return settings


def _email_key(email):
    """(folder, uid) identifying an email -- UIDs are only unique
    within a folder, so everything keys on the pair."""
    return (str(email.get("folder") or ""), str(email["uid"]))


def _valid_priority(value, default="normal"):
    text = str(value or "").strip().lower()
    return text if text in ("high", "normal", "low") else default


def _normalize_item_id(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() or (text[:1] == "-" and text[1:].isdigit()):
            return int(text)
    return None


def _fair_share(remaining, folders_left):
    """This folder's slice of the remaining MAX_EMAILS_PER_RUN budget.

    Ceiling division over the folders still to visit: every remaining
    folder is guaranteed at least one email while budget remains, and
    a busy folder can take at most its proportional share -- it cannot
    starve the folders after it.
    """
    if remaining <= 0 or folders_left <= 0:
        return 0
    return max(1, -(-remaining // folders_left))


def _moved_copy_decision(original):
    """Decision fields for an email that moved folders (new UID, same
    Message-ID): copy the original's decision/reason/priority and its
    user_decision (the plugin's verdict is carried over, never changed
    on the original row). A copy of a skipped email -- or of a review
    nobody has decided on -- is stored as "duplicate" so it does not
    show up twice in the user's lists."""
    decision = original.get("decision")
    user_decision = original.get("user_decision")
    if decision == "skip" or (decision in (None, "review") and not user_decision):
        decision = "duplicate"
    return {
        "decision": decision,
        "priority": _valid_priority(original.get("priority")),
        "reason": original.get("reason") or "",
        "user_decision": user_decision,
    }


def _split_moved_copies(user_id, emails):
    """(decisions, fresh): emails whose Message-ID was already processed
    for this user (in any folder) are copies -- they are recorded
    without an LLM call, inheriting the original's decision."""
    decisions = {}
    fresh = []
    for email in emails:
        key = _email_key(email)
        original = None
        if email.get("message_id"):
            original = db.get_email_by_message_id(user_id, email["message_id"])
        if original is not None and not (
            str(original.get("folder") or "") == key[0]
            and str(original.get("uid")) == key[1]
        ):
            decisions[key] = _moved_copy_decision(original)
            log.info(
                "Email uid=%s folder=%r matches already-processed uid=%s "
                "folder=%r by Message-ID; recording the moved copy "
                "without triage",
                key[1], key[0], original.get("uid"), original.get("folder"),
            )
        else:
            fresh.append(email)
    return decisions, fresh


def _apply_user_rules(settings, emails):
    """Split fresh emails by the user's always/never rules, in code,
    before the LLM (``always`` wins over ``never``).

    Returns (decisions, always_emails, llm_emails): never-matches are
    decided skip here; always-matches are forced track (the LLM still
    sees them later, for priority only -- it cannot skip them).
    """
    decisions = {}
    always_emails = []
    llm_emails = []
    for email in emails:
        key = _email_key(email)
        sender, subject = email.get("sender"), email.get("subject")
        rule = matched_rule(settings.always, sender, subject)
        if rule:
            always_emails.append(email)
            decisions[key] = {
                "decision": "track",
                "priority": "normal",
                "reason": f"Matched your rule: {rule}",
            }
            continue
        rule = matched_rule(settings.never, sender, subject)
        if rule:
            decisions[key] = {
                "decision": "skip",
                "priority": "normal",
                "reason": f"Matched your rule: {rule}",
            }
            continue
        llm_emails.append(email)
    return decisions, always_emails, llm_emails


def _finalise_llm_decisions(settings, llm_emails, llm_decisions, decisions):
    """Merge LLM triage verdicts into ``decisions``, applying the user's
    ``unsure`` setting in code, and recording a review (never leaving
    the email unrecorded) for any email the LLM never decided on --
    the UID watermark would otherwise strand it forever."""
    for email in llm_emails:
        key = _email_key(email)
        verdict = llm_decisions.get(key)
        if verdict is None:
            decisions[key] = {
                "decision": "review",
                "priority": "normal",
                "reason": NO_DECISION_REASON,
            }
            continue
        decision = dict(verdict)
        if decision.get("decision") == "review":
            if settings.unsure == "track":
                decision["decision"] = "track"
                decision["priority"] = "low"
            elif settings.unsure == "skip":
                decision["decision"] = "skip"
        decisions[key] = decision


def _apply_always_priorities(always_emails, llm_decisions, decisions):
    """Always-rule emails still get their priority from the LLM; the
    LLM's decision for them is ignored (the rule forced track)."""
    for email in always_emails:
        verdict = llm_decisions.get(_email_key(email))
        if verdict:
            decisions[_email_key(email)]["priority"] = _valid_priority(
                verdict.get("priority"))


def _action_source_key(action, by_uid):
    """The (folder, uid) an action names, or None. A missing folder is
    tolerated only when the UID matches exactly one tracked email in
    this batch -- UIDs collide across folders."""
    uid = action.get("source_uid")
    if uid is None or str(uid).strip() == "":
        return None
    folder = action.get("source_folder")
    folder = str(folder).strip() if isinstance(folder, str) and folder.strip() else None
    if folder:
        return (folder, str(uid))
    candidates = by_uid.get(str(uid)) or []
    return candidates[0] if len(candidates) == 1 else None


def _none_matches_active(action, active_ids, active_titles):
    """True when a {"op": "none"} names an active item that exists --
    by item_id when given, else by title."""
    item_id = _normalize_item_id(action.get("item_id"))
    if item_id is not None:
        return item_id in active_ids
    title = action.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip().lower() in active_titles
    return False


def _validate_reconcile_actions(actions, tracked_emails, current_items,
                                always_keys, decisions):
    """Check the LLM's reconcile actions against this cycle's decisions.

    Returns the actions worth applying, with guarantees enforced here:

    - every add/none names a tracked email from this batch (by
      (folder, uid)); each email gets at most one add-or-none.
    - every tracked email is covered by an action, or ends up as:
      a synthesized add with the subject as title (always-rule emails),
      or a review demotion -- "The LLM gave no action", or the reason
      from a none action that matches no active item.
    - update/cancel/complete must target an active item; add/update
      priorities are made valid (falling back to the triage decision).
    Demotions are written into ``decisions``.
    """
    tracked_keys = [_email_key(e) for e in tracked_emails]
    tracked_set = set(tracked_keys)
    by_uid = {}
    for key in tracked_keys:
        by_uid.setdefault(key[1], []).append(key)
    email_by_key = {_email_key(e): e for e in tracked_emails}
    active_ids = {
        nid for nid in (_normalize_item_id(i.get("id")) for i in current_items)
        if nid is not None
    }
    active_titles = {
        str(i.get("title") or "").strip().lower() for i in current_items
    }

    kept = []
    covered = set()
    add_none_covered = set()
    demoted = {}

    for action in actions or []:
        if not isinstance(action, dict):
            log.warning("Dropping invalid reconcile action (not an object): %r", action)
            continue
        op = str(action.get("op") or "").strip().lower()
        if op not in ("add", "update", "cancel", "complete", "none"):
            log.warning("Dropping invalid reconcile action (unknown op %r): %r",
                        action.get("op"), action)
            continue
        key = _action_source_key(action, by_uid)

        if op in ("add", "none"):
            if key is None or key not in tracked_set:
                log.warning("Dropping %s action that does not name a tracked "
                            "email from this batch: %r", op, action)
                continue
            if key in demoted or key in add_none_covered:
                log.warning("Dropping duplicate %s action for uid=%s folder=%r "
                            "(already covered)", op, key[1], key[0])
                continue
            if op == "none":
                if not _none_matches_active(action, active_ids, active_titles):
                    demoted[key] = (
                        str(action.get("reason") or "").strip() or NO_ACTION_REASON
                    )
                    log.warning(
                        "uid=%s folder=%r: reconcile said none but no matching "
                        "active item; recording as review", key[1], key[0])
                    continue
                action = dict(action, source_folder=key[0], source_uid=key[1])
                add_none_covered.add(key)
                covered.add(key)
                kept.append(action)
                continue
            # add: stamp the resolved source and a valid priority.
            action = dict(action)
            action["source_folder"], action["source_uid"] = key
            action["priority"] = _valid_priority(
                action.get("priority"), decisions[key].get("priority", "normal"))
            if not isinstance(action.get("source_subject"), str) \
                    or not action["source_subject"].strip():
                action["source_subject"] = email_by_key[key].get("subject") or ""
            add_none_covered.add(key)
            covered.add(key)
            kept.append(action)
            continue

        # update / cancel / complete act on an existing active item.
        item_id = _normalize_item_id(action.get("item_id"))
        if item_id is None or item_id not in active_ids:
            log.warning("Dropping %s action for item_id %r (not an active "
                        "item): %r", op, action.get("item_id"), action)
            continue
        action = dict(action)
        if key is not None and key in tracked_set:
            covered.add(key)
            if op == "update" and _valid_priority(action.get("priority"), None) is None:
                action["priority"] = decisions[key].get("priority", "normal")
        kept.append(action)

    for key in tracked_keys:
        if key in always_keys and key not in covered:
            # Always-rule emails must end as add or update -- even when
            # reconcile gave a none that matches nothing. (If an item
            # already exists for this email, the db layer turns this
            # add into an update of it.)
            email = email_by_key[key]
            kept.append({
                "op": "add",
                "title": (email.get("subject") or "").strip() or "Untitled email",
                "description": None,
                "priority": decisions[key].get("priority", "normal"),
                "source_folder": key[0],
                "source_uid": key[1],
                "source_subject": email.get("subject") or "",
            })
            log.info("uid=%s folder=%r matched an always rule but "
                     "reconcile gave no add/update; adding an item "
                     "from its subject", key[1], key[0])
        elif key in demoted:
            old = decisions[key]
            decisions[key] = {
                "decision": "review",
                "priority": old.get("priority", "normal"),
                "reason": demoted[key],
            }
        elif key not in covered:
            old = decisions[key]
            decisions[key] = {
                "decision": "review",
                "priority": old.get("priority", "normal"),
                "reason": NO_ACTION_REASON,
            }
            log.warning("uid=%s folder=%r was tracked but reconcile gave "
                        "it no action; recording as review", key[1], key[0])
    return kept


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

        # The user's settings (folders/alerts/ci/unsure/rules/instructions)
        # from their Roundcube preference, read fresh every cycle.
        settings = _load_settings(user_id)

        # Fetch oldest unprocessed emails from every watched folder.
        # Each folder has its own processed-UID set and watermark (the
        # lookback date is only a folder's first-run baseline; after
        # that, fetch is by UID watermark -- see imap_client). The
        # MAX_EMAILS_PER_RUN budget is shared fairly so one busy folder
        # cannot starve the others. A folder that fails (renamed or
        # deleted) is logged and recorded on the run, but the other
        # folders are still processed and saved.
        budget = max(0, Config.MAX_EMAILS_PER_RUN)
        fetched_emails = []
        folder_errors = []
        for index, folder in enumerate(settings.folders):
            if budget <= 0:
                break
            share = _fair_share(budget, len(settings.folders) - index)
            try:
                processed_uids = db.get_processed_uids(user_id, folder)
                log.info("Fetching oldest unprocessed emails for user_id=%s "
                         "folder=%r (%d already processed, budget %d)",
                         user_id, folder, len(processed_uids), share)
                emails = imap_client.fetch_new_emails(
                    since_date, exclude_uids=processed_uids,
                    folder=folder, limit=share)
            except Exception as e:
                log.exception("Failed to fetch folder %r for user_id=%s; "
                              "continuing with the other folders", folder, user_id)
                folder_errors.append(f"{folder}: {e}")
                continue
            # Defensive re-filter (fetch_new_emails already excludes these).
            fresh = [e for e in emails if str(e["uid"]) not in processed_uids]
            for email in fresh:
                email.setdefault("folder", folder)
            budget -= len(fresh)
            fetched_emails.extend(fresh)

        if not fetched_emails:
            if folder_errors:
                db.finish_run(run_id, 0, counts,
                              error="; ".join(folder_errors), user_id=user_id)
            else:
                log.info("No new emails to process in any watched folder")
                db.finish_run(run_id, 0, counts, user_id=user_id)
            return

        log.info("Processing %d new emails across %d folder(s)",
                 len(fetched_emails), len(settings.folders))

        # Current state for THIS user only.
        current_items = db.get_active_items(user_id)

        # 1) Moved-email copies: same Message-ID already processed (in
        #    any folder) -> record without an LLM call, copying the
        #    original's decision (see _moved_copy_decision).
        decisions, fresh_emails = _split_moved_copies(user_id, fetched_emails)

        # 2) The user's always/never rules, in code, before the LLM.
        #    `always` wins over `never`.
        rule_decisions, always_emails, llm_emails = _apply_user_rules(
            settings, fresh_emails)
        decisions.update(rule_decisions)
        always_keys = {_email_key(e) for e in always_emails}

        # 3) Triage whatever the rules did not decide -- plus the
        #    always-rule emails, whose priority still comes from the
        #    LLM even though their decision is forced. Examples of the
        #    user's own past decisions teach the LLM. Any failure
        #    (outage, invalid JSON, ...) propagates: nothing is
        #    recorded yet, so the batch is retried next cycle.
        try:
            examples = db.get_decided_email_examples(user_id)
        except Exception:
            log.exception("Could not load decided-email examples for "
                          "user_id=%s; triaging without them", user_id)
            examples = []
        llm_decisions = {}
        triage_input = always_emails + llm_emails
        if triage_input:
            llm_decisions = llm_client.triage_emails(
                triage_input, settings=settings, examples=examples,
                active_titles=[item.get("title") for item in current_items],
                today=today, timezone_name=timezone_name)
        _finalise_llm_decisions(settings, llm_emails, llm_decisions, decisions)
        _apply_always_priorities(always_emails, llm_decisions, decisions)

        # 4) Reconcile the tracked emails against current items, then
        #    enforce coverage in code (see _validate_reconcile_actions).
        tracked_emails = [
            e for e in fresh_emails
            if decisions[_email_key(e)]["decision"] == "track"
        ]
        actions = []
        if tracked_emails:
            raw_actions = llm_client.reconcile_actions(
                tracked_emails, current_items,
                today=today, timezone_name=timezone_name)
            actions = _validate_reconcile_actions(
                raw_actions, tracked_emails, current_items, always_keys, decisions)

        # Stamp every fetched email with its final decision fields
        # (copies included) and log the decision per email. Every
        # fetched email gets a decision -- none is left unrecorded.
        for email in fetched_emails:
            decision = decisions[_email_key(email)]
            email["decision"] = decision["decision"]
            email["reason"] = decision.get("reason") or ""
            email["priority"] = _valid_priority(decision.get("priority"))
            if "user_decision" in decision:
                email["user_decision"] = decision["user_decision"]
            log.info("Email folder=%r uid=%s decision=%s priority=%s reason=%r",
                     _email_key(email)[0], email["uid"], email["decision"],
                     email["priority"], email["reason"])

        # Apply actions and record emails in ONE transaction. A valid []
        # still records the emails as processed (success, nothing to do).
        valid_item_ids = {item["id"] for item in current_items}
        batch_pairs = {_email_key(e) for e in fetched_emails}
        counts = db.apply_actions_and_record_emails(
            actions,
            fetched_emails,
            user_id,
            Config.IMAP_FOLDER,
            valid_item_ids=valid_item_ids,
            batch_uids=batch_pairs,
            today=today,
        )
        emails_processed = len(fetched_emails)
        log.info(
            "Applied: +%d added, %d updated, %d cancelled, %d completed; "
            "%d emails recorded processed",
            counts["added"], counts["updated"], counts["cancelled"],
            counts["completed"], emails_processed,
        )

        # Folder failures were isolated above (the other folders were
        # still saved); record them on the run so they stay visible.
        db.finish_run(run_id, emails_processed, counts,
                      error="; ".join(folder_errors) or None, user_id=user_id)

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
