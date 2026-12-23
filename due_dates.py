"""Due-date helpers: timezone-aware "today", due_date parsing, bucketing.

Kept dependency-free (stdlib + the ``tzdata`` pip package, see
requirements.txt) so it works in the python:3.12-slim image, which ships
without the system tzdata database.
"""

import logging
import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def get_timezone(name=None):
    """Return a ZoneInfo for an IANA name (default: from Config.TIMEZONE)."""
    if name is None:
        # Import here to avoid a circular import at module load time;
        # config.py does not import this module.
        from config import Config

        name = Config.TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as e:
        raise ValueError(
            f"Unknown TIMEZONE {name!r}: expected an IANA timezone name "
            f"(e.g. 'UTC', 'America/Chicago')"
        ) from e


def today_in_timezone(tz_name=None, now=None):
    """Return the calendar date in the given timezone at ``now``.

    ``now`` must be timezone-aware when supplied (for tests); otherwise the
    current UTC time is converted into the target timezone.
    """
    tz = get_timezone(tz_name)
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        raise ValueError("today_in_timezone requires a timezone-aware 'now'")
    return now.astimezone(tz).date()


def parse_due_date(value):
    """Parse an LLM-provided due_date into a ``date`` or ``None``.

    Accepts ``None`` (-> None), a ``date``/``datetime``, or a strict
    ``YYYY-MM-DD`` string. Anything else is invalid: log it and return
    ``None`` (i.e. treat the date as absent), per spec.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if _ISO_DATE_RE.match(text):
            try:
                return date.fromisoformat(text)
            except ValueError:
                pass
        log.warning("Invalid due_date %r; treating as null (expected YYYY-MM-DD)", value)
        return None
    log.warning("Invalid due_date %r (%s); treating as null (expected YYYY-MM-DD)",
                value, type(value).__name__)
    return None


def compute_due_bucket(due_date, today):
    """Map a due_date to the plugin's due_bucket, relative to ``today``.

    overdue or today -> "today"; tomorrow -> "tomorrow";
    up to 7 days from today -> "this_week"; further away or no date -> "other".
    """
    if due_date is None:
        return "other"
    if isinstance(due_date, datetime):
        due_date = due_date.date()
    if due_date <= today:
        return "today"
    delta = (due_date - today).days
    if delta == 1:
        return "tomorrow"
    if delta <= 7:
        return "this_week"
    return "other"
