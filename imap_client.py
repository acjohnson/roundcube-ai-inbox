import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone

import imapclient
from bs4 import BeautifulSoup

from config import Config

log = logging.getLogger(__name__)

# imaplib caps any single response line at 1MB (_MAXLINE). A SEARCH over a
# very large folder returns every UID on one untagged line, blowing past
# that almost immediately. Raise the cap as a safety net (the post-baseline
# fetch below additionally searches in UID windows, so its SEARCH
# responses stay small regardless of folder size).
if getattr(imaplib, "_MAXLINE", 0) < 16_000_000:
    imaplib._MAXLINE = 16_000_000


def connect(folder=None):
    """Connect and select ``folder`` readonly (default: IMAP_FOLDER)."""
    client = imapclient.IMAPClient(
        Config.IMAP_HOST, Config.IMAP_PORT, ssl=Config.IMAP_USE_SSL
    )
    client.login(Config.IMAP_USER, Config.IMAP_PASSWORD)
    client.select_folder(folder or Config.IMAP_FOLDER, readonly=True)
    return client


def _uid_as_int(uid):
    try:
        return int(uid)
    except (TypeError, ValueError):
        return None


_UID_WINDOW = 10000  # UIDs per SEARCH window in the post-baseline fetch


def _sorted_uids(uids):
    """UIDs ascending numerically; non-numeric UIDs (should not happen in
    IMAP) fall back to string order so they are never silently dropped."""
    try:
        return sorted(uids, key=lambda u: int(u))
    except (TypeError, ValueError):
        return sorted(uids, key=lambda u: str(u))


def _folder_uidnext(client, folder=None):
    """UIDNEXT of ``folder`` (first UID never yet assigned), or
    0 when the server will not report it."""
    try:
        status = client.folder_status(folder or Config.IMAP_FOLDER, ["UIDNEXT"])
    except Exception:
        log.warning("Could not read folder UIDNEXT", exc_info=True)
        return 0
    if not hasattr(status, "get"):
        return 0
    for key in ("UIDNEXT", b"UIDNEXT"):
        value = status.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


def _oldest_eligible_uids_windowed(client, eligible, watermark_uid, limit, folder=None):
    """Oldest eligible UIDs via ascending UID-window searches.

    Windows run from just above the watermark UID (the newest processed
    UID; new mail always gets higher UIDs) up to UIDNEXT-1 and stop as
    soon as ``limit`` eligible UIDs are collected, so each SEARCH
    response is a small untagged line even in folders with hundreds of
    thousands of messages (a single SEARCH ALL returns every UID on one
    line and exceeds imaplib's line limit there). Empty windows inside
    the folder are simply skipped -- UIDNEXT, not emptiness, ends the
    scan.

    Returns the UID list (possibly empty), or None when UIDNEXT is
    unavailable and the caller should fall back to SEARCH ALL.
    """
    uidnext = _folder_uidnext(client, folder)
    if not uidnext:
        return None
    found = []
    lo = watermark_uid + 1 if watermark_uid is not None else 1
    while lo < uidnext and len(found) < limit:
        hi = min(lo + _UID_WINDOW - 1, uidnext - 1)
        for uid in _sorted_uids(client.search(["UID", f"{lo}:{hi}"])):
            if eligible(uid):
                found.append(uid)
                if len(found) >= limit:
                    break
        lo = hi + 1
    return found


def fetch_new_emails(since_date, exclude_uids=None, folder=None, limit=None):
    """Fetch up to ``limit`` (default MAX_EMAILS_PER_RUN) oldest
    not-yet-processed emails from ``folder`` (default IMAP_FOLDER).

    Processed UIDs (``exclude_uids``, compared as strings) are filtered out
    FIRST, then the oldest remaining UIDs are taken. Taking the newest N
    first (the old behaviour) meant a backlog larger than
    MAX_EMAILS_PER_RUN whose newest N were already processed would never
    reach the older unprocessed mail.

    The lookback window is only a *first-run baseline*. With no processed
    mail yet for this user we search ``SINCE since_date`` so a brand-new
    worker does not import the folder's entire history. Once this user has
    processed mail, eligibility is governed by a *watermark*: the newest
    processed UID. IMAP UIDs only ever increase, so mail newer than the
    watermark is exactly the mail that arrived after the last processed
    message -- new arrivals, fetched oldest-first regardless of age, so
    a backlog that aged past LOOKBACK_DAYS during an outage (or beyond
    MAX_EMAILS_PER_RUN) is *not* stranded by a date cutoff. Unprocessed
    holes *below* the watermark are history, not backlog, and remain
    permanently out of scope -- otherwise the naive rule "everything
    since the oldest processed UID" would import the folder's entire
    history whenever the processed set spans years with gaps.
    Windowed search (stopping at the limit) keeps every SEARCH response
    small even in folders with hundreds of thousands of messages, where
    one SEARCH ALL line would exceed imaplib's limits.
    Returns list of email dicts in ascending UID (oldest-first) order.
    Each dict is stamped with ``folder`` and its ``message_id``:
    UIDs are only unique within a folder, and the Message-ID lets the
    worker recognise an email that was moved between folders.

    ``folder`` defaults to IMAP_FOLDER; ``limit`` defaults to
    MAX_EMAILS_PER_RUN (the worker passes a per-folder fair share of
    that budget when watching several folders).
    """
    folder = folder or Config.IMAP_FOLDER
    client = connect(folder)
    try:
        exclude = {str(uid) for uid in (exclude_uids or set())}
        exclude_ints = [n for n in (_uid_as_int(u) for u in exclude) if n is not None]
        watermark_uid = max(exclude_ints) if exclude_ints else None

        def _eligible(uid):
            if str(uid) in exclude:
                return False
            if watermark_uid is not None:
                uid_int = _uid_as_int(uid)
                # Non-numeric UID (should not happen in IMAP): keep it
                # eligible rather than silently dropping mail.
                return uid_int is None or uid_int > watermark_uid
            return True

        if limit is None or limit < 0:
            limit = Config.MAX_EMAILS_PER_RUN
        if watermark_uid is not None or since_date is None:
            # Post-baseline: ascending UID windows from above the
            # watermark to UIDNEXT, stopping at the limit (see
            # _oldest_eligible_uids_windowed). SEARCH ALL would return
            # every UID on one line -- fatal in very large folders.
            uids = _oldest_eligible_uids_windowed(client, _eligible, watermark_uid, limit, folder)
            if uids is None:
                log.warning(
                    "Folder UIDNEXT unavailable; falling back to SEARCH ALL "
                    "(slow, and gigantic in very large folders)"
                )
                uids = [u for u in _sorted_uids(client.search(["ALL"])) if _eligible(u)][:limit]
        elif since_date is not None:
            found = client.search(["SINCE", since_date.strftime("%d-%b-%Y")])
            uids = [u for u in _sorted_uids(found) if _eligible(u)][:limit]
        else:  # pragma: no cover - handled by the branches above
            uids = []

        if not uids:
            return []

        emails = []
        for uid in uids:
            data = client.fetch([uid], ["RFC822"])
            # _parse_email always returns a dict for this UID (a logged
            # placeholder for empty/unparseable mail), so such a message
            # is triaged/recorded like any other instead of being
            # re-fetched forever and stalling the oldest-first queue.
            email = _parse_email(data, uid)
            email["folder"] = folder
            emails.append(email)

        return emails
    finally:
        client.logout()


def _raw_message_bytes(data):
    """First RFC822 bytes payload in an IMAP fetch result, or None."""
    if not data or not hasattr(data, "items"):
        return None
    for _uid_val, parts in data.items():
        if not hasattr(parts, "values"):
            continue
        for part in parts.values():
            if isinstance(part, (bytes, bytearray)):
                # Strip the [UID RFC822] prefix some servers include.
                match = re.match(rb"^\[.*?\]\s*", part)
                return bytes(part[match.end():]) if match else bytes(part)
    return None


def _part_text(part):
    """Text content of a mail part; "" on any shape/decoding oddity."""
    try:
        content = part.get_content()
    except Exception:
        log.debug("Could not read content of mail part %r",
                  part.get_content_type(), exc_info=True)
        return ""
    if content is None:
        return ""
    if isinstance(content, (bytes, bytearray)):
        return bytes(content).decode("utf-8", errors="replace")
    return content if isinstance(content, str) else str(content)


def _extract_body(msg):
    """Plain-text body: first non-empty text/plain part, else HTML as text."""
    if msg.is_multipart():
        html_part = None
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/plain":
                text = _part_text(part)
                if text.strip():
                    return text
            elif content_type == "text/html" and html_part is None:
                html_part = part
        return _extract_text(_part_text(html_part)) if html_part is not None else ""

    content_type = msg.get_content_type()
    if content_type == "text/plain":
        return _part_text(msg)
    if content_type == "text/html":
        return _extract_text(_part_text(msg))
    return ""


def _empty_email(uid, reason):
    log.warning("%s (UID %s); returning an empty placeholder so this "
                "message does not stall the queue", reason, uid)
    return {"uid": str(uid), "subject": "", "sender": "", "date": None,
            "body": "", "message_id": None, "delivery": None}


def _message_id(msg):
    """Message-ID header, trimmed with angle brackets kept, or None.

    Capped at 998 chars to fit the ai_inbox_emails.message_id column
    (RFC 5322 line limit); the worker uses it to recognise an email
    moved between folders, which assigns it a new UID.
    """
    value = msg.get("Message-ID") or msg.get("Message-Id")
    text = str(value).strip()[:998] if value else ""
    return text or None


def _subject_sender(msg):
    """Subject/sender exactly as stored in ai_inbox_emails by _parse_email.

    policy.default header objects decode RFC 2047 when stringified; the
    auto-backfill mailbox check compares against these same strings.
    """
    return str(msg.get("Subject", "") or ""), str(msg.get("From", "") or "")


def _first_header(msg, name):
    """First (topmost) occurrence of a header, stringified, or "".

    Servers prepend the headers they add, so the first occurrence is
    the receiving server's own; anything a sender forged sits below
    it and is ignored.
    """
    values = msg.get_all(name, [])
    return str(values[0]) if values else ""


def _strip_header_comments(text):
    """Header text with parenthesised comments removed.

    Authentication-Results ARC blocks carry their own nested
    spf=/dkim=/dmarc= tokens for the forwarded chain; only the
    top-level verdicts describe this hop, so comments go.
    """
    out = []
    depth = 0
    escaped = False
    for ch in text:
        if escaped:
            if depth == 0:
                out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "(":
            depth += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            continue
        if depth == 0:
            out.append(ch)
    return "".join(out)


_AUTH_VERDICTS = frozenset(
    ("pass", "fail", "softfail", "neutral", "none", "temperror", "permerror"))


def _auth_verdicts(msg):
    """SPF/DKIM/DMARC verdicts from the first Authentication-Results
    header (the receiving server's), with an SPF fallback to the
    first Received-SPF header. DMARC/SPF keep their single verdict;
    DKIM collects every signature's verdict (mail often carries
    two). {} when the server adds neither header.
    """
    results = {}
    raw = _strip_header_comments(_first_header(msg, "Authentication-Results"))
    if raw:
        for mech in ("spf", "dkim", "dmarc"):
            verdicts = [v.lower() for v in re.findall(
                r"\b" + mech + r"\s*=\s*([A-Za-z]+)", raw, re.IGNORECASE)
                if v.lower() in _AUTH_VERDICTS]
            if verdicts:
                results[mech] = verdicts if mech == "dkim" else verdicts[0]
    if "spf" not in results:
        received = _first_header(msg, "Received-SPF").strip().lower()
        verdict = received.split("(", 1)[0].strip()
        if verdict in _AUTH_VERDICTS:
            results["spf"] = verdict
    return results


def _spam_check(msg):
    """SpamAssassin summary from the first X-Spam-Status header
    (score, required threshold, matched tests, spam flag), falling
    back to X-Spam-Score / X-Spam-Flag. {} when the server adds
    none of them. Malformed values are skipped, never fatal.
    """
    info = {}
    # Unfold to single spaces first: the tests list wraps across
    # folded lines, and the trailing autolearn=/version= tokens must
    # not be mistaken for test names.
    status = " ".join(_first_header(msg, "X-Spam-Status").split())
    if status:
        match = re.search(r"score=(-?\d+(?:\.\d+)?)", status, re.IGNORECASE)
        if match:
            info["spam_score"] = float(match.group(1))
        match = re.search(r"required=(-?\d+(?:\.\d+)?)", status, re.IGNORECASE)
        if match:
            info["spam_required"] = float(match.group(1))
        match = re.search(r"tests=\[([^\]]*)\]", status, re.IGNORECASE)
        if match is None:
            match = re.search(r"tests=(.+?)(?:\s+\w+=|$)", status, re.IGNORECASE)
        tests_text = match.group(1) if match else ""
        tests = [t.strip().strip("[]") for t in tests_text.split(",")
                 if t.strip().strip("[]")]
        if tests:
            info["spam_tests"] = tests
        if re.match(r"\s*yes\b", status, re.IGNORECASE):
            info["spam_flagged"] = True
    if "spam_score" not in info:
        try:
            info["spam_score"] = float(_first_header(msg, "X-Spam-Score"))
        except ValueError:
            pass
    if not info.get("spam_flagged") \
            and _first_header(msg, "X-Spam-Flag").strip().lower() == "yes":
        info["spam_flagged"] = True
    return info


def _header_address(text):
    """Email address in a header value (display name ignored),
    case-folded, or None. Mirrors worker._sender_address: parseaddr
    first, angle-bracket fallback (parseaddr chokes on bracketed
    comments like "Bob [Acme] <b@x.de>")."""
    from email.utils import parseaddr

    if not text:
        return None
    text = str(text)
    addr = parseaddr(text)[1].strip()
    if "@" not in addr:
        match = re.search(r"<([^<>]+)>", text)
        if match:
            addr = match.group(1).strip()
    addr = addr.casefold()
    return addr if "@" in addr else None


def _domains_related(domain_a, domain_b):
    """True when two domains are equal or one is a subdomain of
    the other, compared on a dot boundary: reply.github.com is
    related to github.com, but evilgithub.com and
    github.com.evil.test are not."""
    return (domain_a == domain_b
            or domain_a.endswith("." + domain_b)
            or domain_b.endswith("." + domain_a))


def _delivery_checks(msg, sender):
    """Delivery-legitimacy clues for the triage LLM, as added by the
    receiving server: SPF/DKIM/DMARC verdicts, the SpamAssassin
    result, the parsed sender address, and any Reply-To at an
    unrelated domain (equal domains and subdomains of each other,
    like github.com / reply.github.com, do not count). {} when
    the server adds
    nothing usable. Clues only -- genuine mail (forwards, mailing
    lists, unsigned local senders) can fail every one of these.
    """
    delivery = {}
    delivery.update(_auth_verdicts(msg))
    delivery.update(_spam_check(msg))
    sender_addr = _header_address(sender)
    if sender_addr:
        delivery["sender_address"] = sender_addr
    reply_to = _header_address(_first_header(msg, "Reply-To"))
    if reply_to:
        delivery["reply_to"] = reply_to
        if sender_addr and not _domains_related(
                reply_to.rsplit("@", 1)[-1], sender_addr.rsplit("@", 1)[-1]):
            delivery["reply_to_differs"] = True
    if set(delivery) == {"sender_address"}:
        # A parseable From address on its own is not a delivery
        # signal (it is already in the prompt's From line); only
        # ride it along when there is something to show with it.
        return {}
    return delivery


def _parse_email(data, uid):
    """Parse raw IMAP data into a dict using Python's email module.

    Always returns a dict for ``uid``: empty or unparseable messages come
    back as a logged empty placeholder (empty subject/body) rather than
    None, so the caller can triage and record them as processed instead of
    re-fetching the same unprocessable message every cycle. Locals are
    initialised on every path (the previous version could reference
    subject/body/date before assignment when a fetch contained no bytes).
    """
    import email as email_lib
    from email import policy
    from email.utils import parsedate_to_datetime

    raw = _raw_message_bytes(data)
    if raw is None:
        return _empty_email(uid, "No RFC822 data in IMAP fetch result")

    try:
        msg = email_lib.message_from_bytes(raw, policy=policy.default)
    except Exception:
        log.warning("Could not parse RFC822 message for UID %s", uid, exc_info=True)
        return _empty_email(uid, "Unparseable RFC822 message")

    subject, sender = _subject_sender(msg)

    date = None
    date_header = msg.get("Date")
    if date_header:
        try:
            date = parsedate_to_datetime(str(date_header))
        except Exception:
            date = None

    body = _extract_body(msg) or ""

    if len(body) > Config.MAX_EMAIL_CHARS:
        body = body[: Config.MAX_EMAIL_CHARS] + "\n[...truncated...]"

    if not subject and not body:
        log.warning("Email UID %s has neither subject nor body; returning "
                    "an empty placeholder so it does not stall the queue", uid)

    return {
        "uid": str(uid),
        "subject": subject,
        "sender": sender,
        "date": date,
        "body": body,
        "message_id": _message_id(msg),
        "delivery": _delivery_checks(msg, sender) or None,
    }


_HEADER_FETCH_BATCH_SIZE = 100


def _parse_headers(data, uid):
    """{subject, sender} from an IMAP header-fetch result, or None."""
    import email as email_lib
    from email import policy

    raw = _raw_message_bytes(data)
    if raw is None:
        return None
    try:
        msg = email_lib.message_from_bytes(raw, policy=policy.default)
    except Exception:
        log.warning("Could not parse headers for UID %s", uid, exc_info=True)
        return {"subject": "", "sender": ""}
    subject, sender = _subject_sender(msg)
    return {"subject": subject, "sender": sender}


def fetch_email_headers(uids, batch_size=_HEADER_FETCH_BATCH_SIZE, folder=None):
    """Fetch Subject/From headers for UIDs, headers-only, in batches.

    Uses BODY.PEEK[HEADER] on a readonly folder, so mail is not marked
    read. Returns {uid_str: {"subject": ..., "sender": ...}} for UIDs
    still present in the mailbox; UIDs no longer present are simply
    absent from the result. Subject/sender are parsed exactly as
    _parse_email stores them. Raises on IMAP failure (callers doing the
    auto-backfill mailbox check must fail the run rather than guess).
    """
    if not batch_size or batch_size < 1:
        batch_size = _HEADER_FETCH_BATCH_SIZE
    wanted = []
    seen = set()
    for uid in uids or []:
        key = str(uid)
        if key not in seen:
            seen.add(key)
            wanted.append(uid)

    headers = {}
    if not wanted:
        return headers

    client = connect(folder)
    try:
        for start in range(0, len(wanted), batch_size):
            batch = wanted[start:start + batch_size]
            data = client.fetch(batch, ["BODY.PEEK[HEADER]"])
            if not data:
                continue
            for uid_key, parts in data.items():
                parsed = _parse_headers({uid_key: parts}, uid_key)
                if parsed is not None:
                    headers[str(uid_key)] = parsed
        return headers
    finally:
        client.logout()


def _extract_text(text):
    """Extract plain text from an HTML string (bytes also accepted)."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", errors="replace")
    if not isinstance(text, str):
        return ""

    # If it looks like HTML, strip tags
    if "<html" in text.lower() or "<div" in text.lower() or "<p" in text.lower():
        soup = BeautifulSoup(text, "lxml")
        text = soup.get_text(separator="\n")

    # Clean up excessive whitespace
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def get_lookback_date(tz_name=None):
    """Return the first-run baseline window start.

    Now in the chosen timezone for this cycle (explicit TIMEZONE, else
    the user's Roundcube preference, else UTC — see due_dates), minus
    LOOKBACK_DAYS. Only used before this user has processed any mail (see
    fetch_new_emails); afterwards the search is by UID baseline, not date,
    so mail that aged past the lookback during an outage is not stranded.
    With no tz_name, due_dates' default (explicit env var, else UTC) applies.
    """
    from due_dates import get_timezone

    now_tz = datetime.now(timezone.utc).astimezone(get_timezone(tz_name))
    return now_tz - timedelta(days=Config.LOOKBACK_DAYS)
