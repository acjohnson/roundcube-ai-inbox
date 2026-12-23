"""Due-date helpers: timezone-aware "today", due_date parsing, bucketing.

Kept dependency-free (stdlib + the ``tzdata`` pip package, see
requirements.txt) so it works in the python:3.12-slim image, which ships
without the system tzdata database.
"""

import logging
import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import phpserialize

log = logging.getLogger(__name__)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Roundcube preferences are a PHP-serialized array in users.preferences.
# Cap what we'll attempt to unserialize (real preferences are far smaller).
_MAX_PREFERENCES_BYTES = 1_000_000


def get_timezone(name=None):
    """Return a ZoneInfo for an IANA name.

    With no name: the explicit TIMEZONE env var (Config.TIMEZONE) if set,
    else UTC. (Per-user Roundcube-preference selection lives in
    choose_timezone(); this default is only for callers without a user.)
    """
    if name is None:
        # Import here to avoid a circular import at module load time;
        # config.py does not import this module.
        from config import Config

        name = (Config.TIMEZONE or "").strip() or "UTC"
    elif isinstance(name, str):
        name = name.strip() or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as e:
        raise ValueError(
            f"Unknown TIMEZONE {name!r}: expected an IANA timezone name "
            f"(e.g. 'UTC', 'America/Chicago')"
        ) from e


def parse_roundcube_preferences(raw):
    """Parse Roundcube's PHP-serialized ``users.preferences`` safely.

    Returns a dict (possibly empty). NULL/empty/corrupt input, a
    non-array top level, an oversized blob, or any serialized PHP object
    yields {} — phpserialize is used *without* an object_hook, so objects
    are rejected rather than constructed. Never raises.
    """
    if raw is None:
        return {}
    if isinstance(raw, str):
        data = raw.encode("utf-8", errors="surrogateescape")
    elif isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
    else:
        log.warning("Roundcube preferences have unexpected type %s; ignoring",
                    type(raw).__name__)
        return {}
    if not data:
        return {}
    if len(data) > _MAX_PREFERENCES_BYTES:
        log.warning("Roundcube preferences too large (%d bytes); ignoring",
                    len(data))
        return {}
    try:
        result = phpserialize.loads(data, decode_strings=True)
    except Exception as e:
        log.warning("Could not parse Roundcube preferences (%s); ignoring them", e)
        return {}
    if not isinstance(result, dict):
        log.warning("Roundcube preferences are not an array (got %s); ignoring them",
                    type(result).__name__)
        return {}
    return result


def _preference_value(preferences, key):
    if not isinstance(preferences, dict):
        return None
    if key in preferences:
        return preferences[key]
    return preferences.get(key.encode("utf-8"))


def choose_timezone(explicit=None, preferences=None):
    """Choose this cycle's timezone. Returns (tz_name, source).

    Order: (a) explicit TIMEZONE if non-empty — an *invalid* explicit
    value raises ValueError (it is an operator error, not a fallback);
    (b) ``ai_inbox_timezone`` from Roundcube preferences; (c) ``timezone``
    from the same preferences unless it is "auto"; (d) UTC. Unknown or
    malformed preference values fall through to the next option and log.
    """
    explicit = explicit.strip() if isinstance(explicit, str) else explicit
    if explicit:
        zone = get_timezone(explicit)  # raises ValueError if invalid
        return zone.key, "TIMEZONE env var"

    for key, source in (
        ("ai_inbox_timezone", "Roundcube preference 'ai_inbox_timezone'"),
        ("timezone", "Roundcube preference 'timezone'"),
    ):
        value = _preference_value(preferences, key)
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).decode("utf-8", errors="replace")
        if not isinstance(value, str):
            continue
        name = value.strip()
        if not name or name.lower() == "auto":
            continue
        try:
            zone = ZoneInfo(name)
        except Exception:
            log.warning("Ignoring unknown timezone %r from %s; falling through",
                        name, source)
            continue
        return zone.key, source

    return "UTC", "default UTC"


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
