import logging
import re
import signal
import subprocess
import sys
import time
from datetime import timezone
from email.utils import parseaddr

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
TOO_LONG_REASON = "The LLM response was too long for this email"
FIRED_AND_RESOLVED_REASON = "Fired and resolved"
PLUGIN_DECISION_REASON = "Matched your decision in AI Inbox"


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


def _load_plugin_examples(user_id):
    """The user's saved plugin decisions (``ai_inbox_examples``
    preference), validated; [] when absent or unreadable. Read-only:
    the worker never writes this key."""
    preferences = db.get_user_preferences(user_id)
    raw = preferences.get("ai_inbox_examples") \
        if isinstance(preferences, dict) else None
    entries = _parse_plugin_examples(raw)
    if entries:
        log.info("Loaded %d saved AI Inbox decision(s) from plugin "
                 "preferences for user_id=%s", len(entries), user_id)
    return entries


def _merge_examples(plugin_entries, db_examples, limit=30):
    """Prompt examples: saved plugin decisions (newest first) merged
    with the decided-email rows -- total capped at ``limit``,
    balanced between track and skip (even split, then top up from
    whichever side has more), plugin entries first within each side
    so they are not crowded out by older rows. Tracks are listed
    before skips (as from ``get_decided_email_examples``)."""
    def _side(entries, decision):
        return [e for e in entries if e.get("decision") == decision]

    plugin_prompt = [
        {"sender": e["sender"], "subject": e["subject"],
         "decision": e["decision"]}
        for e in plugin_entries]
    tracks = _side(plugin_prompt, "track") + _side(db_examples or [], "track")
    skips = _side(plugin_prompt, "skip") + _side(db_examples or [], "skip")
    half = limit // 2
    chosen_tracks = tracks[:half]
    chosen_skips = skips[:half]
    budget = limit - len(chosen_tracks) - len(chosen_skips)
    if budget > 0:
        extra = tracks[half:half + budget]
        chosen_tracks += extra
        budget -= len(extra)
    if budget > 0:
        chosen_skips += skips[half:half + budget]
    return chosen_tracks + chosen_skips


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


def _uid_sort_value(uid):
    try:
        return (0, int(uid), "")
    except (TypeError, ValueError):
        return (1, 0, str(uid))


def _date_sort_value(value):
    """Comparable timestamp for an email date: aware values use their
    epoch, naive values are taken as UTC, missing dates sort last."""
    if value is None:
        return float("inf")
    try:
        if getattr(value, "tzinfo", None) is not None:
            return value.timestamp()
        return value.replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return float("inf")


def _sort_emails_for_processing(emails):
    """Order fetched emails by date, oldest first, chunk by chunk.

    Within each folder the order must stay UID-ascending: chunks are
    saved one by one, and recording UID 10 while UID 9 (same folder)
    sits in a later, failed chunk would move the folder's watermark
    past 9 forever. So each email's effective date is the running
    maximum of dates within its folder (in UID order) -- globally
    oldest-effective-date first, per-folder UID order always kept.
    """
    by_folder = {}
    for email in emails:
        by_folder.setdefault(str(email.get("folder") or ""), []).append(email)
    decorated = []
    for folder, group in by_folder.items():
        running = float("-inf")
        for email in sorted(group, key=lambda e: _uid_sort_value(e["uid"])):
            running = max(running, _date_sort_value(email.get("date")))
            decorated.append((
                running, folder, _uid_sort_value(email["uid"]),
                str(email["uid"]), email))
    decorated.sort(key=lambda item: item[:4])
    return [item[4] for item in decorated]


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


def _norm_message_id(value):
    """Trimmed Message-ID for comparisons (angle brackets kept)."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _header_fingerprint(email):
    """(sender, subject) trimmed -- a moved copy must match these too,
    so a reused Message-ID cannot hide a different email."""
    return (
        str(email.get("sender") or "").strip(),
        str(email.get("subject") or "").strip(),
    )


def _moved_copy_decision(original=None):
    """Decision fields for a moved-email copy: always "duplicate" with
    user_decision NULL, so the plugin never lists the same email twice
    and decision examples never double-count it. Reason/priority are
    copied from the original when known (context for the user)."""
    return {
        "decision": "duplicate",
        "priority": _valid_priority(original.get("priority")) if original else "normal",
        "reason": (original.get("reason") or "") if original else "",
        "user_decision": None,
    }


def _plugin_match_text(value):
    """Subject comparison form for saved plugin decisions:
    whitespace-collapsed and case-folded (the plugin's stored header
    text may differ from the worker's in case/quoting details)."""
    return " ".join(str(value or "").split()).casefold()


def _sender_address(text):
    """The email address in a From header value, case-folded, or
    None when there is none. The plugin and the worker format the
    same From header differently (quoting, comments, RFC 2047
    decoding -- the worker can even lose the address entirely), so
    saved decisions compare addresses, never the full text."""
    if not text:
        return None
    text = str(text)
    addr = parseaddr(text)[1].strip()
    if "@" not in addr:
        # parseaddr chokes on e.g. "Bob [Acme] <b@x.de>" (brackets);
        # fall back to the angle-bracketed address.
        match = re.search(r"<([^<>]+)>", text)
        if match:
            addr = match.group(1).strip()
    addr = addr.casefold()
    return addr if "@" in addr else None


def _parse_plugin_examples(raw):
    """Validated ``ai_inbox_examples`` entries from the plugin's
    preferences (newest first): the user's track/skip decisions for
    emails that had no ``ai_inbox_emails`` row when decided. Missing
    or malformed data yields [] -- never fails the run. Each entry
    keeps decision, sender, subject, normalized message_id (or
    None), uid and folder (or None) for prompting and matching."""
    if isinstance(raw, dict):
        # A PHP serialized list parses back as an int-keyed dict.
        def _key_order(k):
            return (0, k) if isinstance(k, int) else (1, str(k))
        items = [raw[k] for k in sorted(raw, key=_key_order)]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    entries = []
    for item in items[:30]:
        if not isinstance(item, dict):
            continue
        item = {(k.decode("utf-8", "surrogateescape")
                 if isinstance(k, (bytes, bytearray)) else k): v
                for k, v in item.items()}
        decision = str(item.get("decision") or "").strip().lower()
        if decision not in ("track", "skip"):
            continue
        sender = item.get("sender")
        subject = item.get("subject")
        if not isinstance(sender, str) or not isinstance(subject, str):
            continue
        raw_mid = item.get("message_id")
        message_id = _norm_message_id(raw_mid) \
            if isinstance(raw_mid, str) else None
        raw_uid = item.get("uid")
        uid = str(raw_uid).strip() \
            if raw_uid is not None and str(raw_uid).strip() else None
        raw_folder = item.get("folder")
        folder = raw_folder.strip() \
            if isinstance(raw_folder, str) and raw_folder.strip() else None
        entries.append({
            "decision": decision,
            "sender": sender,
            "subject": subject,
            "message_id": message_id,
            "uid": uid,
            "folder": folder,
        })
    return entries


def _plugin_entry_matches(entry, email):
    """True when a saved plugin decision entry is about this email.

    With a Message-ID: same Message-ID and subject, plus either the
    same uid + folder or the same sender address (case-insensitive,
    display name ignored -- the plugin and the worker format the
    From header differently). Two missing addresses never match.
    Without a Message-ID: same uid + folder."""
    if entry.get("message_id"):
        email_mid = _norm_message_id(email.get("message_id"))
        if email_mid is None or email_mid != entry["message_id"]:
            return False
        if (_plugin_match_text(email.get("subject"))
                != _plugin_match_text(entry.get("subject"))):
            return False
        email_folder = str(email.get("folder") or Config.IMAP_FOLDER)
        if (entry.get("uid") is not None
                and entry.get("folder") is not None
                and entry["uid"] == str(email.get("uid"))
                and entry["folder"] == email_folder):
            return True
        entry_addr = _sender_address(entry.get("sender"))
        email_addr = _sender_address(email.get("sender"))
        return entry_addr is not None and entry_addr == email_addr
    if entry.get("uid") is None or entry.get("folder") is None:
        return False
    email_folder = str(email.get("folder") or Config.IMAP_FOLDER)
    return (entry["uid"] == str(email.get("uid"))
            and entry["folder"] == email_folder)


def _split_moved_copies(user_id, emails):
    """(decisions, fresh): emails recognisable as email already
    processed for this user are copies -- recorded without an LLM call
    as "duplicate" (see _moved_copy_decision).

    An email is a copy when its Message-ID matches an already-processed
    email (in any folder) AND sender and subject match too -- a reused
    Message-ID alone must not hide a different email. The same check
    also catches copies within this very run (e.g. one message sitting
    in two watched folders): the first occurrence is triaged normally,
    later ones are copies.
    """
    decisions = {}
    fresh = []
    by_message_id = {}   # normalised Message-ID -> DB row (or None), cached
    seen_in_run = {}     # normalised Message-ID -> (sender, subject) first seen
    for email in emails:
        key = _email_key(email)
        message_id = _norm_message_id(email.get("message_id"))
        fingerprint = _header_fingerprint(email)
        copy_of = None
        if message_id:
            if message_id not in by_message_id:
                by_message_id[message_id] = db.get_email_by_message_id(
                    user_id, message_id)
            original = by_message_id[message_id]
            if (
                original is not None
                and _header_fingerprint(original) == fingerprint
                and not (
                    str(original.get("folder") or "") == key[0]
                    and str(original.get("uid")) == key[1]
                )
            ):
                copy_of = original
            elif seen_in_run.get(message_id) == fingerprint:
                copy_of = "same-run"
            seen_in_run.setdefault(message_id, fingerprint)
        if copy_of is not None:
            decisions[key] = _moved_copy_decision(
                copy_of if copy_of != "same-run" else None)
            if copy_of == "same-run":
                log.info(
                    "Email uid=%s folder=%r duplicates another email "
                    "fetched this run (same Message-ID, sender and "
                    "subject); recording as duplicate without triage",
                    key[1], key[0],
                )
            else:
                log.info(
                    "Email uid=%s folder=%r matches already-processed "
                    "uid=%s folder=%r by Message-ID, sender and subject; "
                    "recording as duplicate without triage",
                    key[1], key[0], copy_of.get("uid"), copy_of.get("folder"),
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


def _apply_plugin_examples(entries, emails):
    """Decide emails the user already decided in the plugin (saved
    as ``ai_inbox_examples`` because they had no row yet) without
    asking the LLM. Returns (decisions, remaining_emails). For
    "track" the plugin has already created the item, so excluding
    the email from triage/reconcile also prevents a duplicate --
    and never reopens it if it was completed/cancelled meanwhile."""
    decisions = {}
    remaining = []
    for email in emails:
        match = next(
            (e for e in entries if _plugin_entry_matches(e, email)), None)
        if match is None:
            remaining.append(email)
            continue
        key = _email_key(email)
        decisions[key] = {
            "decision": match["decision"],
            "priority": "normal",
            "reason": PLUGIN_DECISION_REASON,
            "user_decision": match["decision"],
        }
        log.info("uid=%s folder=%r matches your saved AI Inbox "
                 "decision (%s); recording it without asking the LLM",
                 key[1], key[0], match["decision"])
    return decisions, remaining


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


def _action_related_key(action, by_uid):
    """The (folder, uid) a none action's related email names, or None.
    Folder may be omitted when the UID matches exactly one tracked
    email in this batch."""
    uid = action.get("related_uid")
    if uid is None or str(uid).strip() == "":
        return None
    folder = action.get("related_folder")
    folder = str(folder).strip() if isinstance(folder, str) and folder.strip() else None
    if folder:
        return (folder, str(uid))
    candidates = by_uid.get(str(uid)) or []
    return candidates[0] if len(candidates) == 1 else None


def _validate_reconcile_actions(actions, tracked_emails, current_items,
                                always_keys, decisions):
    """Check the LLM's reconcile actions against this chunk's decisions.

    Returns the actions worth applying. Several actions may cover one
    email (two tasks, cancel + add, ...). Guarantees enforced here:

    - adds and nones must name a tracked email from this chunk;
      update/cancel/complete must target an active item. Priorities on
      add/update are made valid (falling back to the triage decision).
    - an update/cancel/complete without a (usable) source is attributed
      to the chunk's only uncovered tracked email when there is exactly
      one; otherwise it stays unattributed -- and then an always-rule
      email is NOT given a synthesized add (the stray action may be
      its), it is recorded as review instead.
    - a none may instead point at another email in the chunk
      (related_folder/related_uid), settled in chunk order:
      * "repeat" requires that email to have a kept add or update, else
        review. Repeats of a firing email that a later email resolved:
        before the resolving email they share its fate (skip, "Fired
        and resolved"); after it, the alert is firing again, so the
        suppressed add is moved to the repeat email and further repeats
        point at it.
      * "resolved" naming an email with a kept add pairs the two as
        skip ("Fired and resolved", add suppressed) -- also for
        always-rule emails. Naming an email with exactly one kept
        update instead completes that item (sourced at the resolving
        email; both stay tracked); with several updated items the
        resolving email is review. With no related email the alert has
        no item: skip with the reason -- for always rules too. Naming
        an email that comes later in the chunk is ignored (an alert
        cannot resolve before it fires): the resolving email is skip
        with no item and the later email keeps its add/update.
    - a none relying on an item that a kept complete/cancel closes in
      this chunk is fine at or before the closing email's position;
      after it the alert is firing again, so the first such email gets
      a new item from its subject (and triage priority) and later
      repeats share it. If the closing action has no known source,
      the relying email is review. An update targeting the closed
      item is settled the same way by position: at or before the
      closing email it is kept and applied before the closer; after
      it, it becomes an add from that email (keeping its title,
      description, due_date and priority, else the email's subject),
      or the email is treated as a repeat of the replacement item
      when one already exists in this chunk. An update with no known
      source is dropped when its item is closed here (its position
      relative to the closer cannot be determined).
    - every tracked email ends covered, synthesized (always rules), or
      demoted to review in ``decisions`` with a reason. A final check
      enforces: any email still stored "track" must be named by a kept
      add/update/cancel/complete (an update only while its item is
      still open at the email's position), a kept none matching an
      item visible at its position, or a kept none whose related
      email has a kept add/update with its anchors visible there --
      otherwise it becomes review ("The LLM gave no action").
    """
    tracked_keys = [_email_key(e) for e in tracked_emails]
    tracked_set = set(tracked_keys)
    position = {key: i for i, key in enumerate(tracked_keys)}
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
    add_keys = set()
    updates_by_key = {}   # tracked key -> [(stamped action, item_id), ...]
    demoted = {}
    sourceless = []       # kept update/cancel/complete without a tracked source
    deferred_nones = []   # (action, key, related_key)
    pair_skip = set()     # keys stored skip as "Fired and resolved"
    pairs = {}            # firing key -> [resolving keys]
    skip_resolved = {}    # key -> reason (resolved alert, no item)
    converted_items = set()  # item_ids already completed by a conversion
    alias = {}            # firing key -> key its add was moved to

    def _stamp(action, key):
        action = dict(action)
        action["source_folder"], action["source_uid"] = key[0], key[1]
        return action

    def _source_of(action):
        folder = action.get("source_folder")
        uid = action.get("source_uid")
        if not isinstance(folder, str) or not folder.strip() or uid is None:
            return None
        return (folder.strip(), str(uid))

    # Phase 1: adds and item operations; collect nones for phase 2.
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

        if op == "none":
            if key is None or key not in tracked_set:
                log.warning("Dropping none action that does not name a tracked "
                            "email from this batch: %r", action)
                continue
            deferred_nones.append((action, key, _action_related_key(action, by_uid)))
            continue

        if op == "add":
            if key is None or key not in tracked_set:
                log.warning("Dropping add action that does not name a tracked "
                            "email from this batch: %r", action)
                continue
            action = _stamp(action, key)
            action["priority"] = _valid_priority(
                action.get("priority"), decisions[key].get("priority", "normal"))
            if not isinstance(action.get("source_subject"), str) \
                    or not action["source_subject"].strip():
                action["source_subject"] = email_by_key[key].get("subject") or ""
            covered.add(key)
            add_keys.add(key)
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
            action = _stamp(action, key)
            covered.add(key)
            if op == "update":
                updates_by_key.setdefault(key, []).append((action, item_id))
                if _valid_priority(action.get("priority"), None) is None:
                    action["priority"] = decisions[key].get("priority", "normal")
        else:
            sourceless.append(action)
        kept.append(action)

    def _related_of(related_key, key):
        """Usable related tracked key for a none from ``key``, or None."""
        if related_key is None or related_key == key or related_key not in tracked_set:
            return None
        return related_key

    def _outcome_of(action):
        return str(action.get("related_outcome") or "").strip().lower()

    def _reason_of(action):
        return str(action.get("reason") or "").strip()

    def _move_adds(firing_key, new_key):
        """Move a paired firing email's kept adds to a re-firing email."""
        moved = False
        for kept_action in kept:
            if str(kept_action.get("op") or "").strip().lower() == "add" \
                    and _source_of(kept_action) == firing_key:
                kept_action["source_folder"] = new_key[0]
                kept_action["source_uid"] = new_key[1]
                kept_action["source_subject"] = (
                    email_by_key[new_key].get("subject") or "")
                moved = True
        if not moved:
            return False
        add_keys.discard(firing_key)
        add_keys.add(new_key)
        alias[firing_key] = new_key
        # Point any further repeats at the email now holding the add.
        last_resolver_pos = max(position[r] for r in pairs.get(firing_key, []))
        for candidate in kept:
            if str(candidate.get("op") or "").strip().lower() != "none":
                continue
            src = _source_of(candidate)
            if src is None or src == new_key or src not in position:
                continue
            if _action_related_key(candidate, by_uid) == firing_key \
                    and position[src] > last_resolver_pos:
                candidate["related_folder"] = new_key[0]
                candidate["related_uid"] = new_key[1]
        for cand_action, cand_key, _rk in deferred_nones:
            if cand_key == new_key or position.get(cand_key, -1) <= last_resolver_pos:
                continue
            if _action_related_key(cand_action, by_uid) == firing_key:
                cand_action["related_folder"] = new_key[0]
                cand_action["related_uid"] = new_key[1]
        log.info("Alert fired again at uid=%s folder=%r after resolving; "
                 "moved the suppressed add from uid=%s folder=%r to it",
                 new_key[1], new_key[0], firing_key[1], firing_key[0])
        return True


    # Phase 2a: "resolved" nones -- settle resolved pairs first.
    for action, key, related_key in deferred_nones:
        if _outcome_of(action) != "resolved":
            continue
        related = _related_of(related_key, key)
        reason = _reason_of(action)
        if related is None:
            # Alert resolved, no item anywhere: skip (always rules too).
            covered.add(key)
            kept.append(_stamp(action, key))
            skip_resolved[key] = reason or "Alert resolved"
            continue
        if position[related] > position[key]:
            # The resolution names an email that comes AFTER it in the
            # chunk: an alert cannot resolve before it fires. Ignore
            # the relation -- this email is a resolved alert with no
            # item (skip), and the later email keeps its add/update.
            stamped = _stamp(action, key)
            for field in ("related_folder", "related_uid", "related_outcome"):
                stamped.pop(field, None)
            covered.add(key)
            kept.append(stamped)
            skip_resolved[key] = reason or "Alert resolved"
            log.info("uid=%s folder=%r resolves uid=%s folder=%r which "
                     "comes later in the chunk; ignoring the relation",
                     key[1], key[0], related[1], related[0])
            continue
        if related in add_keys:
            # Fired and resolved within this chunk: no item. Both are
            # stored skip (also for always rules); the firing email's
            # adds are suppressed in phase 4 -- unless a later repeat
            # re-fires the alert and the add is moved to it (phase 2b).
            pair_skip.add(key)
            pair_skip.add(related)
            pairs.setdefault(related, []).append(key)
            covered.add(key)
            kept.append(_stamp(action, key))
        elif updates_by_key.get(related):
            distinct = {iid for (_a, iid) in updates_by_key[related]}
            if len(distinct) == 1:
                # The related email updated one active item and this
                # email resolves it: complete that item, sourced here.
                # Both emails stay tracked (the update is kept too).
                item_id = next(iter(distinct))
                covered.add(key)
                kept.append(_stamp(action, key))
                if item_id not in converted_items:
                    converted_items.add(item_id)
                    kept.append({
                        "op": "complete",
                        "item_id": item_id,
                        "source_folder": key[0],
                        "source_uid": key[1],
                    })
                    log.info("uid=%s folder=%r resolves the item updated by "
                             "uid=%s folder=%r; completing item_id=%s",
                             key[1], key[0], related[1], related[0], item_id)
            else:
                demoted[key] = reason or NO_ACTION_REASON
                log.warning("uid=%s folder=%r resolves an alert whose email "
                            "updated several items; recording as review",
                            key[1], key[0])
        else:
            # Firing email has no kept add/update: still a fired+resolved
            # pair within the chunk -- both skip, nothing to suppress.
            pair_skip.add(key)
            pair_skip.add(related)
            pairs.setdefault(related, []).append(key)
            covered.add(key)
            kept.append(_stamp(action, key))

    # Phase 2b: "repeat" nones (related given, outcome not resolved).
    for action, key, related_key in deferred_nones:
        related = _related_of(related_key, key)
        if related is None or _outcome_of(action) == "resolved":
            continue
        if key in pair_skip:
            continue  # already settled as skip by its own resolved none
        reason = _reason_of(action)
        # Follow the add if it was moved after this repeat's target fired
        # again (see _move_adds below).
        effective = related
        while effective in alias:
            effective = alias[effective]
        if related in pairs:
            last_resolver_pos = max(position[r] for r in pairs[related])
            if position[key] < last_resolver_pos:
                # Fired again before the resolution email: shares the
                # pair's fate.
                pair_skip.add(key)
                covered.add(key)
                kept.append(_stamp(action, key))
                continue
            if position[key] > last_resolver_pos and _move_adds(related, key):
                covered.add(key)
                kept.append(_stamp(action, key))
                continue
            # Nothing to move (no kept add): fall through to plain
            # repeat validation, which will demote it to review.
        if effective in add_keys or effective in updates_by_key:
            covered.add(key)
            kept.append(_stamp(action, key))
        else:
            demoted[key] = reason or NO_ACTION_REASON
            log.warning("uid=%s folder=%r: repeat none points at uid=%s "
                        "folder=%r which has no kept add/update; "
                        "recording as review", key[1], key[0],
                        related[1], related[0])

    # Phase 2c: remaining nones (no related email, not resolved): they
    # must match an active item, else the email is demoted to review.
    for action, key, related_key in deferred_nones:
        if _outcome_of(action) == "resolved" or _related_of(related_key, key) is not None:
            continue
        if key in pair_skip or key in covered:
            continue
        if _none_matches_active(action, active_ids, active_titles):
            covered.add(key)
            kept.append(_stamp(action, key))
        else:
            demoted[key] = _reason_of(action) or NO_ACTION_REASON
            log.warning("uid=%s folder=%r: reconcile said none but no matching "
                        "active item; recording as review", key[1], key[0])

    # Phase 3: attribute sourceless item operations when exactly one
    # tracked email is still uncovered.
    for action in list(sourceless):
        uncovered = [k for k in tracked_keys if k not in covered]
        if len(uncovered) != 1:
            break
        target = uncovered[0]
        action["source_folder"], action["source_uid"] = target
        covered.add(target)
        sourceless.remove(action)
        if str(action.get("op") or "").strip().lower() == "update":
            updates_by_key.setdefault(target, []).append(
                (action, _normalize_item_id(action.get("item_id"))))
            if _valid_priority(action.get("priority"), None) is None:
                action["priority"] = decisions[target].get("priority", "normal")
        log.info("Attributed sourceless %s (item_id %r) to uid=%s folder=%r: "
                 "the only uncovered tracked email",
                 action.get("op"), action.get("item_id"), target[1], target[0])

    # Phase 3.5: items closed within this chunk. A kept none may rely
    # on an item (by id/title, or via the related email's kept update)
    # that a kept complete/cancel closes in this same chunk. Compared
    # with the closing email's position: at or before it the none is
    # fine; after it the alert is firing again, so the first such
    # email gets a new item from its subject (later ones share it by
    # pointing at that email). If the closing action has no known
    # source the position is unknowable: the email is review.
    closing_pos = {}        # item_id -> earliest closing email position
    closing_unknown = set()  # item_ids closed only by sourceless actions
    for kept_action in kept:
        if str(kept_action.get("op") or "").strip().lower() \
                not in ("complete", "cancel"):
            continue
        closing_id = _normalize_item_id(kept_action.get("item_id"))
        if closing_id is None:
            continue
        closing_src = _source_of(kept_action)
        if closing_src is not None and closing_src in position:
            closing_p = position[closing_src]
            if closing_id not in closing_pos or closing_p < closing_pos[closing_id]:
                closing_pos[closing_id] = closing_p
        else:
            closing_unknown.add(closing_id)
    closing_unknown -= set(closing_pos)

    def _anchor_item_ids(none_action):
        """Active item ids a none names directly (item_id, else title)."""
        named_id = _normalize_item_id(none_action.get("item_id"))
        if named_id is not None:
            return {named_id} if named_id in active_ids else set()
        title = none_action.get("title")
        if isinstance(title, str) and title.strip():
            wanted = title.strip().lower()
            ids = set()
            for item in current_items:
                if str(item.get("title") or "").strip().lower() == wanted:
                    nid = _normalize_item_id(item.get("id"))
                    if nid is not None:
                        ids.add(nid)
            return ids
        return set()

    def _none_state(none_action, src, add_sources):
        """How a kept none's reliance stands at ``src``'s position:
        "good" (an anchor is visible there, or the related email has a
        kept add), "refire" (every anchor was closed earlier in this
        chunk -- the alert is firing again), "unknown" (every anchor
        was closed by a sourceless action), or "none" (no anchors)."""
        rel = _action_related_key(none_action, by_uid)
        if rel is not None and (rel == src or rel not in tracked_set):
            rel = None
        if rel is not None:
            effective = rel
            while effective in alias:
                effective = alias[effective]
            if effective in add_sources:
                return "good", set()
        anchor_ids = _anchor_item_ids(none_action)
        if rel is not None:
            for (_upd_action, upd_id) in updates_by_key.get(rel, []):
                anchor_ids.add(upd_id)
        if not anchor_ids:
            return "none", set()
        src_pos = position[src]
        refire_ids = set()
        has_unknown = False
        for anchor_id in anchor_ids:
            if anchor_id in closing_pos:
                if src_pos > closing_pos[anchor_id]:
                    refire_ids.add(anchor_id)
                else:
                    return "good", set()
            elif anchor_id in closing_unknown:
                has_unknown = True
            else:
                return "good", set()
        if refire_ids:
            return "refire", refire_ids
        if has_unknown:
            return "unknown", set()
        return "none", set()

    def _item_open_at(item_id, src):
        """True when ``item_id`` (closed in this chunk, if at all) is
        still open at email ``src``'s position: not closed here, or
        closed at/after ``src``. An item closed only by a sourceless
        action is never known-open."""
        if item_id in closing_pos:
            return src in position and position[src] <= closing_pos[item_id]
        return item_id not in closing_unknown

    def _try_rescue_repeat(key):
        """A repeat demoted earlier may now point at an email that has
        gained an add (a re-fire add, phase 3.5 or 3.6): let it share
        that item. Returns True when rescued."""
        for def_action, def_key, _def_rel in deferred_nones:
            if def_key != key or _outcome_of(def_action) == "resolved":
                continue
            def_related = _related_of(
                _action_related_key(def_action, by_uid), key)
            if def_related is None:
                continue
            effective = def_related
            while effective in alias:
                effective = alias[effective]
            if effective in add_keys:
                covered.add(key)
                del demoted[key]
                kept.append(_stamp(def_action, key))
                log.info("uid=%s folder=%r repeat now shares the item "
                         "of uid=%s folder=%r added above; stored track",
                         key[1], key[0], effective[1], effective[0])
                return True
        return False

    named_now = {
        _source_of(a) for a in kept
        if _source_of(a) is not None and _source_of(a) in tracked_set
        and str(a.get("op") or "").strip().lower()
        in ("add", "update", "cancel", "complete")
    }
    kept_nones_by_key = {}
    for kept_action in kept:
        if str(kept_action.get("op") or "").strip().lower() == "none":
            none_src = _source_of(kept_action)
            if none_src is not None:
                kept_nones_by_key.setdefault(none_src, []).append(kept_action)

    refire_by_item = {}  # closed item_id -> email key holding its new item
    for key in tracked_keys:
        if key in pair_skip or key in skip_resolved or key in named_now:
            continue
        if key in demoted:
            _try_rescue_repeat(key)
            continue
        email_nones = kept_nones_by_key.get(key, [])
        if not email_nones:
            continue
        states = [_none_state(a, key, add_keys) for a in email_nones]
        if any(state == "good" for state, _ids in states):
            continue
        refire_ids = set()
        for state, ids in states:
            if state == "refire":
                refire_ids |= ids
        if refire_ids:
            missing = [iid for iid in refire_ids if iid not in refire_by_item]
            if missing:
                email = email_by_key[key]
                kept.append({
                    "op": "add",
                    "title": (email.get("subject") or "").strip()
                             or "Untitled email",
                    "description": None,
                    "priority": decisions[key].get("priority", "normal"),
                    "source_folder": key[0],
                    "source_uid": key[1],
                    "source_subject": email.get("subject") or "",
                })
                add_keys.add(key)
                named_now.add(key)
                for iid in refire_ids:
                    refire_by_item.setdefault(iid, key)
                log.info("uid=%s folder=%r fires again after item %s was "
                         "closed in this chunk; adding a new item from "
                         "its subject", key[1], key[0],
                         ", ".join(str(i) for i in sorted(missing)))
            else:
                # Share the replacement item: point the refire nones at
                # the email that holds it.
                for none_action, (state, ids) in zip(email_nones, states):
                    if state != "refire":
                        continue
                    holder = refire_by_item[min(ids)]
                    none_action["related_folder"] = holder[0]
                    none_action["related_uid"] = holder[1]
                    none_action["related_outcome"] = "repeat"
            continue
        if any(state == "unknown" for state, _ids in states):
            reason = ""
            for none_action, (state, _ids) in zip(email_nones, states):
                if state == "unknown":
                    reason = _reason_of(none_action)
                    break
            covered.discard(key)
            demoted[key] = reason or NO_ACTION_REASON
            log.warning("uid=%s folder=%r relies on an item closed in this "
                        "chunk by an unattributed action; recording as "
                        "review", key[1], key[0])

    # Phase 3.6: updates targeting items closed within this chunk.
    # Same position rule as phase 3.5: at/before the closing email
    # the update is kept (and applied before the closer below);
    # after it, the alert is firing again -- the update becomes an
    # add from that email keeping its fields, unless a replacement
    # item already exists in this chunk, in which case the email is
    # a repeat of it. When the closing position is unknown
    # (sourceless closer) the update is kept only if the email is
    # otherwise covered; a sourceless update on a closed item is
    # dropped (its position relative to the closer is unknowable).
    def _kept_index(action):
        for i, kept_action in enumerate(kept):
            if kept_action is action:
                return i
        return None

    def _forget_update(src, action):
        entries = updates_by_key.get(src)
        if not entries:
            return
        remaining = [(a, iid) for (a, iid) in entries if a is not action]
        if remaining:
            updates_by_key[src] = remaining
        else:
            del updates_by_key[src]

    naming_counts = {}
    for kept_action in kept:
        count_src = _source_of(kept_action)
        if count_src is not None and count_src in tracked_set \
                and str(kept_action.get("op") or "").strip().lower() \
                in ("add", "update", "cancel", "complete"):
            naming_counts[count_src] = naming_counts.get(count_src, 0) + 1

    update_entries = []
    for kept_action in kept:
        if str(kept_action.get("op") or "").strip().lower() != "update":
            continue
        upd_id = _normalize_item_id(kept_action.get("item_id"))
        if upd_id is None:
            continue
        upd_src = _source_of(kept_action)
        if upd_src is not None and upd_src not in tracked_set:
            upd_src = None
        update_entries.append((kept_action, upd_src, upd_id))

    for upd_action, upd_src, upd_id in update_entries:
        if upd_src is None:
            if upd_id in closing_pos or upd_id in closing_unknown:
                idx = _kept_index(upd_action)
                if idx is not None:
                    del kept[idx]
                log.warning("Dropping sourceless update for item_id %s "
                            "closed in this chunk (its position relative "
                            "to the closer cannot be determined): %r",
                            upd_id, upd_action)
            continue
        if upd_src in pair_skip or upd_src in skip_resolved:
            continue  # stored skip either way; leave the update as-is
        upd_pos = position[upd_src]
        if upd_id in closing_pos and upd_pos > closing_pos[upd_id]:
            holder = refire_by_item.get(upd_id)
            idx = _kept_index(upd_action)
            if idx is None:
                continue
            if holder is not None and holder != upd_src:
                kept[idx] = {
                    "op": "none",
                    "source_folder": upd_src[0],
                    "source_uid": upd_src[1],
                    "related_folder": holder[0],
                    "related_uid": holder[1],
                    "related_outcome": "repeat",
                    "reason": _reason_of(upd_action)
                              or "Alert firing again; covered by the "
                                 "replacement item",
                }
                _forget_update(upd_src, upd_action)
                naming_counts[upd_src] -= 1
                log.info("uid=%s folder=%r updates item %s after it was "
                         "closed in this chunk; treating it as a repeat "
                         "of the replacement item from uid=%s folder=%r",
                         upd_src[1], upd_src[0], upd_id,
                         holder[1], holder[0])
            elif holder == upd_src or upd_src in add_keys:
                # This email already holds the replacement item (its
                # own kept add): no second item for the same firing.
                del kept[idx]
                _forget_update(upd_src, upd_action)
                naming_counts[upd_src] -= 1
                refire_by_item.setdefault(upd_id, upd_src)
                log.info("uid=%s folder=%r updates item %s after it was "
                         "closed in this chunk but already has its own "
                         "item; dropping the update",
                         upd_src[1], upd_src[0], upd_id)
            else:
                email = email_by_key[upd_src]
                upd_title = upd_action.get("title")
                new_action = {
                    "op": "add",
                    "title": upd_title.strip()
                             if isinstance(upd_title, str) and upd_title.strip()
                             else ((email.get("subject") or "").strip()
                                   or "Untitled email"),
                    "priority": _valid_priority(
                        upd_action.get("priority"),
                        decisions[upd_src].get("priority", "normal")),
                    "source_folder": upd_src[0],
                    "source_uid": upd_src[1],
                    "source_subject": email.get("subject") or "",
                }
                if "description" in upd_action and (
                        upd_action["description"] is None
                        or isinstance(upd_action["description"], str)):
                    new_action["description"] = upd_action["description"]
                if "due_date" in upd_action:
                    new_action["due_date"] = upd_action["due_date"]
                kept[idx] = new_action
                _forget_update(upd_src, upd_action)
                add_keys.add(upd_src)
                refire_by_item[upd_id] = upd_src
                log.info("uid=%s folder=%r updates item %s after it was "
                         "closed in this chunk; turning the update into "
                         "an add from this email",
                         upd_src[1], upd_src[0], upd_id)
        elif upd_id in closing_unknown:
            others = naming_counts.get(upd_src, 0) - 1
            if others > 0 or kept_nones_by_key.get(upd_src):
                continue  # otherwise covered; applied before the closer below
            idx = _kept_index(upd_action)
            if idx is not None:
                del kept[idx]
            _forget_update(upd_src, upd_action)
            naming_counts[upd_src] -= 1
            covered.discard(upd_src)
            demoted.setdefault(upd_src,
                               _reason_of(upd_action) or NO_ACTION_REASON)
            log.warning("uid=%s folder=%r updates item %s closed in this "
                        "chunk by an unattributed action; recording as "
                        "review", upd_src[1], upd_src[0], upd_id)

    # Repeats demoted earlier may now share an item created above
    # (a converted update): re-check them.
    for demoted_key in list(demoted):
        if demoted_key not in pair_skip \
                and demoted_key not in skip_resolved:
            _try_rescue_repeat(demoted_key)

    # Apply kept updates before the complete/cancel closing their
    # item (updates at/before the closer, or position unknown),
    # whatever order the LLM listed them in.
    first_closer = {}
    for kept_action in kept:
        if str(kept_action.get("op") or "").strip().lower() \
                in ("complete", "cancel"):
            closer_id = _normalize_item_id(kept_action.get("item_id"))
            if closer_id is not None and closer_id not in first_closer:
                first_closer[closer_id] = kept_action
    movable_by_item = {}
    movable_ids = set()
    for kept_action in kept:
        if str(kept_action.get("op") or "").strip().lower() != "update":
            continue
        upd_id = _normalize_item_id(kept_action.get("item_id"))
        if upd_id is None or upd_id not in first_closer:
            continue
        upd_src = _source_of(kept_action)
        if upd_src is None or upd_src not in position:
            continue
        if upd_id in closing_unknown \
                or position[upd_src] <= closing_pos.get(upd_id, -1):
            movable_by_item.setdefault(upd_id, []).append(kept_action)
            movable_ids.add(id(kept_action))
    if movable_ids:
        reordered = []
        for kept_action in kept:
            if id(kept_action) in movable_ids:
                continue
            if str(kept_action.get("op") or "").strip().lower() \
                    in ("complete", "cancel"):
                closer_id = _normalize_item_id(kept_action.get("item_id"))
                if first_closer.get(closer_id) is kept_action:
                    reordered.extend(movable_by_item.get(closer_id, []))
            reordered.append(kept_action)
        kept = reordered
        log.info("Applying %d kept update(s) before the complete/cancel "
                 "closing their item in this chunk", len(movable_ids))

    # Phase 4: suppress adds for firing emails paired with a resolution
    # (adds moved to a re-firing email now name that email, so they
    # survive), then settle every tracked email's stored decision.
    if pair_skip:
        kept = [
            a for a in kept
            if not (
                str(a.get("op") or "").strip().lower() == "add"
                and _source_of(a) in pair_skip
            )
        ]
    for key in tracked_keys:
        old = decisions[key]
        if key in pair_skip:
            decisions[key] = {
                "decision": "skip",
                "priority": old.get("priority", "normal"),
                "reason": FIRED_AND_RESOLVED_REASON,
            }
        elif key in skip_resolved:
            decisions[key] = {
                "decision": "skip",
                "priority": old.get("priority", "normal"),
                "reason": skip_resolved[key],
            }
        elif key in covered:
            pass  # stays track
        elif key in always_keys and sourceless:
            # An unattributed update/cancel/complete is still floating
            # around; it may belong to this email, so do NOT synthesize
            # a possible duplicate item -- record review instead.
            decisions[key] = {
                "decision": "review",
                "priority": old.get("priority", "normal"),
                "reason": NO_ACTION_REASON,
            }
            log.warning("uid=%s folder=%r matched an always rule but has no "
                        "action and an unattributed item operation remains; "
                        "recording as review", key[1], key[0])
        elif key in always_keys:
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
            decisions[key] = {
                "decision": "review",
                "priority": old.get("priority", "normal"),
                "reason": demoted[key],
            }
        else:
            decisions[key] = {
                "decision": "review",
                "priority": old.get("priority", "normal"),
                "reason": NO_ACTION_REASON,
            }
            log.warning("uid=%s folder=%r was tracked but reconcile gave "
                        "it no action; recording as review", key[1], key[0])

    # Phase 5: final invariant -- an email may only stay "track" when
    # something kept actually speaks for it. Checked AFTER suppression
    # and moves above, so no case can lose an email silently.
    named = set()
    add_sources = set()
    for kept_action in kept:
        op = str(kept_action.get("op") or "").strip().lower()
        src = _source_of(kept_action)
        if src is None:
            continue
        if op in ("add", "update", "cancel", "complete"):
            if op == "update":
                # An update only speaks for its email while its item
                # is still open at that email's position (phase 3.6
                # converts later ones; this is the backstop).
                upd_id = _normalize_item_id(kept_action.get("item_id"))
                if upd_id is not None and not _item_open_at(upd_id, src):
                    continue
            named.add(src)
            if op == "add":
                add_sources.add(src)
    # A none speaks for its email only when an anchor is visible at
    # the email's position: an item closed by a kept complete/cancel
    # in this chunk counts for emails up to the closing one, and not
    # for emails after it (phases 3.5/3.6 synthesize a replacement
    # item for those; anything left over here is not valid coverage).
    valid_none = set()
    for kept_action in kept:
        if str(kept_action.get("op") or "").strip().lower() != "none":
            continue
        src = _source_of(kept_action)
        if src is None or src not in position:
            continue
        state, _ids = _none_state(kept_action, src, add_sources)
        if state == "good":
            valid_none.add(src)
    for key in tracked_keys:
        if decisions[key].get("decision") != "track":
            continue
        if key in named or key in valid_none:
            continue
        decisions[key] = {
            "decision": "review",
            "priority": decisions[key].get("priority", "normal"),
            "reason": NO_ACTION_REASON,
        }
        log.warning("uid=%s folder=%r stays tracked but no kept action speaks "
                    "for it (no add/update/cancel/complete naming it, no "
                    "valid none); recording as review", key[1], key[0])
    return kept


def _process_chunk(user_id, settings, chunk_emails, copy_decisions, examples,
                   current_items, today, timezone_name, plugin_entries=()):
    """Triage + reconcile + save ONE chunk of emails (one transaction).

    ``copy_decisions`` holds pre-decided moved-email copies for the
    whole run; this chunk's copies are stamped from it without any LLM
    call. Returns the db counts for the chunk. Any LLM/DB failure
    propagates -- nothing in this chunk is recorded, so it is retried
    next cycle.
    """
    decisions = {}
    fresh_emails = []
    for email in chunk_emails:
        key = _email_key(email)
        if key in copy_decisions:
            decisions[key] = copy_decisions[key]
        else:
            fresh_emails.append(email)

    # Decisions the user already made in the plugin for emails that
    # had no row yet (saved as ai_inbox_examples): follow them
    # without asking the LLM. Runs after the copy split (same-run
    # copies stay "duplicate") and before the rules (a specific
    # per-email decision beats a matching rule).
    plugin_decisions, fresh_emails = _apply_plugin_examples(
        plugin_entries, fresh_emails)
    decisions.update(plugin_decisions)

    # The user's always/never rules, in code, before the LLM.
    # `always` wins over `never`.
    rule_decisions, always_emails, llm_emails = _apply_user_rules(
        settings, fresh_emails)
    decisions.update(rule_decisions)
    always_keys = {_email_key(e) for e in always_emails}

    # Triage whatever the rules did not decide -- plus the always-rule
    # emails, whose priority still comes from the LLM even though their
    # decision is forced. Examples of the user's own past decisions
    # teach the LLM.
    llm_decisions = {}
    triage_input = always_emails + llm_emails
    if triage_input:
        llm_decisions = llm_client.triage_emails(
            triage_input, settings=settings, examples=examples,
            active_titles=[item.get("title") for item in current_items],
            today=today, timezone_name=timezone_name)
    _finalise_llm_decisions(settings, llm_emails, llm_decisions, decisions)
    _apply_always_priorities(always_emails, llm_decisions, decisions)

    # Reconcile the tracked emails against current items, then enforce
    # coverage in code (see _validate_reconcile_actions). Emails whose
    # reconcile response truncated even alone are recorded as review
    # with a clear reason; the rest still get their actions.
    tracked_emails = [
        e for e in fresh_emails
        if decisions[_email_key(e)]["decision"] == "track"
    ]
    actions = []
    if tracked_emails:
        raw_actions, too_long_keys = llm_client.reconcile_actions(
            tracked_emails, current_items,
            today=today, timezone_name=timezone_name)
        if too_long_keys:
            for key in too_long_keys:
                old = decisions[key]
                decisions[key] = {
                    "decision": "review",
                    "priority": old.get("priority", "normal"),
                    "reason": TOO_LONG_REASON,
                }
            tracked_emails = [
                e for e in tracked_emails if _email_key(e) not in too_long_keys]
        if tracked_emails:
            actions = _validate_reconcile_actions(
                raw_actions, tracked_emails, current_items, always_keys, decisions)

    # Stamp every email in the chunk with its final decision fields
    # (copies included) and log the decision per email. Every email
    # gets a decision -- none is left unrecorded.
    for email in chunk_emails:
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
    batch_pairs = {_email_key(e) for e in chunk_emails}
    return db.apply_actions_and_record_emails(
        actions,
        chunk_emails,
        user_id,
        Config.IMAP_FOLDER,
        valid_item_ids=valid_item_ids,
        batch_uids=batch_pairs,
        today=today,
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

        # Oldest first (per-folder UID order kept -- see
        # _sort_emails_for_processing), then handled in chunks of
        # TRIAGE_BATCH_SIZE: triage + reconcile + one transaction per
        # chunk, reloading this user's active items before each chunk
        # so earlier chunks' items are visible to later ones. A chunk
        # that fails stops the run with the error recorded and earlier
        # chunks saved; because folders are recorded in UID order, no
        # later email can strand an earlier one below its watermark.
        ordered_emails = _sort_emails_for_processing(fetched_emails)

        # Moved-email copies are decided up front (no LLM call per copy);
        # each chunk stamps its copies from this map.
        copy_decisions, _fresh_emails = _split_moved_copies(
            user_id, ordered_emails)

        try:
            plugin_entries = _load_plugin_examples(user_id)
        except Exception:
            log.exception("Could not load saved AI Inbox decisions for "
                          "user_id=%s; ignoring them", user_id)
            plugin_entries = []
        try:
            db_examples = db.get_decided_email_examples(user_id)
        except Exception:
            log.exception("Could not load decided-email examples for "
                          "user_id=%s; triaging without them", user_id)
            db_examples = []
        examples = _merge_examples(plugin_entries, db_examples)

        chunk_size = max(1, Config.TRIAGE_BATCH_SIZE)
        chunk_error = None
        for start in range(0, len(ordered_emails), chunk_size):
            chunk = ordered_emails[start:start + chunk_size]
            try:
                current_items = db.get_active_items(user_id)
                chunk_counts = _process_chunk(
                    user_id, settings, chunk, copy_decisions, examples,
                    current_items, today=today, timezone_name=timezone_name,
                    plugin_entries=plugin_entries)
            except Exception as e:
                chunk_error = str(e)
                log.exception("Processing chunk of emails %d-%d of %d failed; "
                              "stopping (earlier chunks remain saved, this "
                              "chunk is retried next cycle)",
                              start + 1, start + len(chunk), len(ordered_emails))
                break
            for key in counts:
                counts[key] += chunk_counts[key]
            emails_processed += len(chunk)
            log.info(
                "Chunk applied: +%d added, %d updated, %d cancelled, "
                "%d completed; %d emails recorded processed so far",
                chunk_counts["added"], chunk_counts["updated"],
                chunk_counts["cancelled"], chunk_counts["completed"],
                emails_processed,
            )

        # Folder failures were isolated above (the other folders were
        # still processed); a chunk failure stops the run with earlier
        # chunks saved. Record whatever happened on the run, together
        # with the counts that were actually saved.
        error_parts = list(folder_errors)
        if chunk_error:
            error_parts.append(chunk_error)
        db.finish_run(run_id, emails_processed, counts,
                      error="; ".join(error_parts) or None, user_id=user_id)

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
