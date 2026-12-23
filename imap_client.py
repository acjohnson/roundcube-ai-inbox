import logging
import re
from datetime import datetime, timedelta, timezone

import imapclient
from bs4 import BeautifulSoup

from config import Config

log = logging.getLogger(__name__)


def connect():
    client = imapclient.IMAPClient(
        Config.IMAP_HOST, Config.IMAP_PORT, ssl=Config.IMAP_USE_SSL
    )
    client.login(Config.IMAP_USER, Config.IMAP_PASSWORD)
    client.select_folder(Config.IMAP_FOLDER, readonly=True)
    return client


def fetch_new_emails(since_date, exclude_uids=None):
    """Fetch up to MAX_EMAILS_PER_RUN oldest not-yet-processed emails.

    Processed UIDs (``exclude_uids``, compared as strings) are filtered out
    FIRST, then the oldest remaining UIDs are taken. Taking the newest N
    first (the old behaviour) meant a backlog larger than
    MAX_EMAILS_PER_RUN whose newest N were already processed would never
    reach the older unprocessed mail. Returns list of email dicts in
    ascending UID (oldest-first) order.
    """
    client = connect()
    try:
        since_str = since_date.strftime("%d-%b-%Y")
        criteria = ["SINCE", since_str]
        uids = client.search(criteria)

        if not uids:
            return []

        exclude = {str(uid) for uid in (exclude_uids or set())}
        # IMAP UIDs are ascending ints; sort numerically so "oldest first"
        # does not depend on server/client ordering quirks.
        try:
            ordered = sorted(uids, key=lambda u: int(u))
        except (TypeError, ValueError):
            ordered = sorted(uids, key=lambda u: str(u))
        candidates = [uid for uid in ordered if str(uid) not in exclude]
        uids = candidates[: Config.MAX_EMAILS_PER_RUN]

        emails = []
        for uid in uids:
            data = client.fetch([uid], ["RFC822"])
            if not data:
                continue
            email = _parse_email(data, uid)
            if email:
                emails.append(email)

        return emails
    finally:
        client.logout()


def _parse_email(data, uid):
    """Parse raw IMAP data into a dict using Python's email module."""
    import email as email_lib
    from email import policy

    for uid_val, parts in data.items():
        for part in parts.values():
            if not isinstance(part, (bytes, bytearray)):
                continue
            # Strip the [UID RFC822] prefix
            match = re.match(rb"^\[.*?\]\s*", part)
            if match:
                raw = part[match.end():]
            else:
                raw = part

            msg = email_lib.message_from_bytes(raw, policy=policy.default)
            subject = msg.get("Subject", "") or ""
            sender = msg.get("From", "") or ""
            date = msg.get("Date")
            if date:
                from email.utils import parsedate_to_datetime
                try:
                    date = parsedate_to_datetime(date)
                except Exception:
                    date = None
            else:
                date = None

            # Extract plain text body
            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        body = part.get_content()
                        break
                if not body:
                    for part in msg.walk():
                        if part.get_content_type() == "text/html":
                            body = _extract_text(part.get_content().encode("utf-8"))
                            break
            else:
                content_type = msg.get_content_type()
                if content_type == "text/plain":
                    body = msg.get_content()
                elif content_type == "text/html":
                    body = _extract_text(msg.get_content().encode("utf-8"))

    # Truncate body
    if len(body) > Config.MAX_EMAIL_CHARS:
        body = body[: Config.MAX_EMAIL_CHARS] + "\n[...truncated...]"

    if not subject and not body:
        return None

    return {
        "uid": str(uid),
        "subject": subject,
        "sender": sender,
        "date": date,
        "body": body,
    }


def _decode_header(value):
    """Decode RFC 2047 encoded headers."""
    # Remove the "HEADER:" prefix
    if ":" in value:
        value = value.split(":", 1)[1].strip()
    try:
        import email.header

        decoded = email.header.decode_header(value)
        parts = []
        for text, charset in decoded:
            if isinstance(text, bytes):
                parts.append(text.decode(charset or "utf-8", errors="replace"))
            else:
                parts.append(text)
        return "".join(parts)
    except Exception:
        return value


def _extract_text(raw_bytes):
    """Extract plain text from raw email body bytes."""
    try:
        text = raw_bytes.decode("utf-8", errors="replace")
    except Exception:
        return ""

    # If it looks like HTML, strip tags
    if "<html" in text.lower() or "<div" in text.lower() or "<p" in text.lower():
        soup = BeautifulSoup(text, "lxml")
        text = soup.get_text(separator="\n")

    # Clean up excessive whitespace
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def _parse_date(date_str):
    """Parse an IMAP date string into a datetime."""
    if not date_str:
        return None
    # Remove "DATE:" prefix
    if ":" in date_str:
        date_str = date_str.split(":", 1)[1].strip()
    try:
        from email.utils import parsedate_to_datetime

        return parsedate_to_datetime(date_str)
    except Exception:
        return None


def get_lookback_date():
    """Return the date to start fetching from.

    Based on "today" in the configured TIMEZONE (not server-local time):
    the current instant in that timezone, minus LOOKBACK_DAYS. The returned
    aware datetime's calendar date is what fetch_new_emails puts in SINCE.
    """
    from due_dates import get_timezone

    now_tz = datetime.now(timezone.utc).astimezone(get_timezone())
    return now_tz - timedelta(days=Config.LOOKBACK_DAYS)
