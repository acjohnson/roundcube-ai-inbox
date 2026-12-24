"""User settings from the Roundcube plugin's ``ai_inbox_settings`` preference.

The plugin stores them in ``users.preferences``; ``db.get_user_preferences``
already decodes that blob (incl. PHP serialization). This module turns the
raw mapping into the typed settings the worker acts on, applying the
documented defaults for missing or invalid values, and evaluates the
user's always/never rules.

PHP lists arrive as dicts with integer keys (e.g. ``{0: "INBOX", 1:
"Alert"}``); :func:`_as_string_list` flattens those ordered by key, and
also accepts real lists/tuples.
"""

import logging

log = logging.getLogger(__name__)

# Values documented by the plugin contract. Anything else falls back to
# the default rather than failing the run.
ALERT_LEVELS = ("all", "warning", "critical", "none")
CI_MODES = ("main", "all", "none")
UNSURE_ACTIONS = ("review", "track", "skip")


class InboxSettings:
    """Validated view of one user's ``ai_inbox_settings`` preference."""

    def __init__(self, folders, alerts, ci, unsure, always, never, instructions):
        self.folders = folders          # list[str], UTF-8 folder names
        self.alerts = alerts            # all|warning|critical|none
        self.ci = ci                    # main|all|none
        self.unsure = unsure            # review|track|skip
        self.always = always            # list[str] rules
        self.never = never              # list[str] rules
        self.instructions = instructions  # str, may be ""

    def __repr__(self):
        return (
            f"InboxSettings(folders={self.folders!r}, alerts={self.alerts!r}, "
            f"ci={self.ci!r}, unsure={self.unsure!r}, always={self.always!r}, "
            f"never={self.never!r}, instructions={self.instructions[:40]!r}...)"
        )


def _as_string_list(value):
    """Flatten a PHP-list (dict with int keys) or list into [str, ...].

    Dict keys are ordered numerically when they parse as ints, so
    ``{1: "b", 0: "a"}`` becomes ``["a", "b"]``. Non-string entries are
    coerced with ``str()``; ``None`` entries are dropped.
    """
    if value is None:
        return []
    if isinstance(value, dict):
        def _key(k):
            try:
                return (0, int(k), "")
            except (TypeError, ValueError):
                return (1, 0, str(k))
        items = [value[k] for k in sorted(value, key=_key)]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = [value]
    return [str(v) for v in items if v is not None]


def _enum(value, allowed, default, key):
    text = str(value).strip().lower() if value is not None else ""
    if text in allowed:
        return text
    if value is not None and text:
        log.warning(
            "Ignoring invalid ai_inbox_settings.%s=%r; using %r", key, value, default
        )
    return default


def parse_settings(raw, default_folder):
    """Build :class:`InboxSettings` from the raw preference mapping.

    ``raw`` is whatever ``db.get_user_preferences`` returned for
    ``ai_inbox_settings`` (a dict, or None/garbage when unset). Missing
    or invalid keys fall back to the documented defaults; blank folder
    names are dropped, and an all-blank/missing folders value falls back
    to ``[default_folder]``.
    """
    if not isinstance(raw, dict):
        raw = {}

    folders = [f.strip() for f in _as_string_list(raw.get("folders")) if f.strip()]
    if not folders:
        folders = [default_folder]

    always = [r.strip() for r in _as_string_list(raw.get("always")) if r.strip()]
    never = [r.strip() for r in _as_string_list(raw.get("never")) if r.strip()]

    instructions = raw.get("instructions")
    if not isinstance(instructions, str):
        instructions = "" if instructions is None else str(instructions)

    return InboxSettings(
        folders=folders,
        alerts=_enum(raw.get("alerts"), ALERT_LEVELS, "all", "alerts"),
        ci=_enum(raw.get("ci"), CI_MODES, "main", "ci"),
        unsure=_enum(raw.get("unsure"), UNSURE_ACTIONS, "review", "unsure"),
        always=always,
        never=never,
        instructions=instructions,
    )


def rule_matches(rule, sender, subject):
    """True when ``rule`` matches the email's sender/subject.

    A rule is a case-insensitive substring of the sender or of the
    subject. ``a | b`` means ``a`` in the sender AND ``b`` in the
    subject (both parts non-empty). Empty rules never match.
    """
    rule = (rule or "").strip()
    if not rule:
        return False
    sender_l = (sender or "").lower()
    subject_l = (subject or "").lower()
    if "|" in rule:
        left, _, right = rule.partition("|")
        left, right = left.strip().lower(), right.strip().lower()
        return bool(left and right and left in sender_l and right in subject_l)
    needle = rule.lower()
    return needle in sender_l or needle in subject_l


def matched_rule(rules, sender, subject):
    """Return the first rule in ``rules`` matching the email, else None."""
    for rule in rules or []:
        if rule_matches(rule, sender, subject):
            return rule.strip()
    return None
