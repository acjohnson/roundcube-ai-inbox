import json
import logging
import time
from datetime import datetime

import requests

from config import Config
from due_dates import today_in_timezone

log = logging.getLogger(__name__)


class LLMResponseError(ValueError):
    """The LLM response was not usable JSON array output.

    Raised instead of returning [] so callers record the run as failed and
    retry the same emails next cycle. A genuinely empty list ([]) is still
    a success.
    """

TRIAGE_SYSTEM_PROMPT = """You are an email triage assistant. Identify which emails contain actionable items worth tracking.

Relevant emails contain:
- Appointments or scheduled events (meetings, doctor visits, school events, etc.)
- Cancellations or rescheduling of existing events
- Deadlines or due dates
- Action items or tasks directed at the user
- Important communications from family (kids, spouse)
- Follow-ups that require a response

NOT relevant:
- Newsletters, marketing, promotions
- Social media notifications
- FYI / informational emails with no action needed
- Automated system emails (password resets, delivery confirmations, etc.)
- Purely social conversations with no actionable content

Respond ONLY with a JSON array of UIDs that are relevant. Example:
["12345", "12346"]

If no emails are relevant, respond with: []"""

RECONCILE_SYSTEM_PROMPT = """You are an inbox assistant that tracks action items from emails.
You receive the current list of tracked items and relevant new emails. Your job is to reconcile:
- ADD new action items from the new emails
- UPDATE existing items if details changed (e.g., time change)
- CANCEL items that are superseded (e.g., appointment cancelled)
- COMPLETE items that are clearly done (e.g., "confirmed, see you then")

Rules:
- Only track actionable items (appointments, deadlines, tasks, follow-ups).
- due_date must be a real calendar date in YYYY-MM-DD format, or null if no
  date is mentioned. Do not invent dates, and never return a due_bucket.
- Resolve relative dates ("tomorrow", "next Friday", "in three days") in an
  email against THAT EMAIL'S date, not against today. The user message tells
  you today's date for emails dated today; each email also shows its own date.
- For "update", include only the fields you are changing. To clear a date,
  set "due_date": null explicitly.
- Be concise in titles (under 80 chars). Use description for details.
- If an email cancels or reschedules something, cancel the old item and add the new one.
- Respond ONLY with a JSON array. No markdown, no explanation.

JSON format:
[
  {"op": "add", "title": "...", "description": "...", "due_date": "2026-01-15", "source_uid": "...", "source_subject": "..."},
  {"op": "update", "item_id": 1, "title": "...", "description": "...", "due_date": "2026-01-16"},
  {"op": "cancel", "item_id": 2},
  {"op": "complete", "item_id": 3}
]

If there are no changes, respond with an empty array: []"""


def call_llm(current_items, new_emails, today=None, timezone_name=None):
    """Multi-pass LLM call: triage then reconcile.

    ``today`` is a ``date`` in ``timezone_name`` (the timezone chosen for
    this cycle — explicit TIMEZONE, else the user's Roundcube preference,
    else UTC; see due_dates.choose_timezone). When today is not supplied
    it is computed in timezone_name (or the explicit env var / UTC when
    timezone_name is also omitted). Raises LLMResponseError (or a
    transport error) on failure -- callers must not treat that as
    "nothing to do".
    """
    if not new_emails:
        return []

    # Pass 1: Triage — identify relevant emails
    relevant_emails = _triage(new_emails)
    log.info("Triage: %d/%d emails relevant", len(relevant_emails), len(new_emails))

    if not relevant_emails:
        return []

    # Pass 2: Reconcile — produce actions from relevant emails
    actions = _reconcile(current_items, relevant_emails, today=today,
                         timezone_name=timezone_name)
    log.info("Reconcile: %d actions", len(actions))
    return actions


def _triage(new_emails):
    """Pass 1: Ask LLM which emails are relevant for tracking."""
    user_prompt = _build_triage_prompt(new_emails)
    content = _chat(TRIAGE_SYSTEM_PROMPT, user_prompt)
    uids = _parse_uid_list(content)

    # Filter to only UIDs that were actually in the input
    valid_uids = {e["uid"] for e in new_emails}
    relevant = [e for e in new_emails if e["uid"] in uids]
    return relevant


def _reconcile(current_items, relevant_emails, today=None, timezone_name=None):
    """Pass 2: Ask LLM to reconcile items based on relevant emails."""
    user_prompt = _build_reconcile_prompt(
        current_items, relevant_emails, today=today, timezone_name=timezone_name)
    content = _chat(RECONCILE_SYSTEM_PROMPT, user_prompt)
    return _parse_actions(content)


def _chat(system_prompt, user_prompt):
    """Low-level LLM chat call with retry and exponential backoff."""
    url = f"{Config.LLM_API_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {Config.LLM_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": Config.LLM_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": Config.LLM_TEMPERATURE,
        "max_tokens": Config.LLM_MAX_TOKENS,
    }

    last_error = None
    for attempt in range(1, Config.LLM_MAX_RETRIES + 1):
        try:
            log.info("LLM call attempt %d/%d at %s", attempt, Config.LLM_MAX_RETRIES, url)
            resp = requests.post(url, json=payload, headers=headers, timeout=Config.LLM_TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"].strip()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                requests.exceptions.HTTPError) as e:
            last_error = e
            if attempt < Config.LLM_MAX_RETRIES:
                delay = Config.LLM_RETRY_DELAY * (2 ** (attempt - 1))
                log.warning("LLM call failed (attempt %d/%d): %s. Retrying in %ds...",
                            attempt, Config.LLM_MAX_RETRIES, e, delay)
                time.sleep(delay)
            else:
                log.error("LLM call failed after %d attempts: %s", Config.LLM_MAX_RETRIES, e)
                raise

    raise last_error


def _build_triage_prompt(new_emails):
    """Build the triage prompt with shorter bodies to keep it lightweight."""
    parts = ["Which of these emails contain actionable items worth tracking?"]
    parts.append("")
    for email in new_emails:
        date_str = email["date"].strftime("%Y-%m-%d %H:%M") if email.get("date") else "unknown"
        parts.append(f"UID: {email['uid']} | From: {email['sender']} | Date: {date_str} | Subject: {email['subject']}")
        # Use shorter body for triage — enough to judge relevance
        body = email["body"][:500]
        parts.append(body)
        parts.append("")
    parts.append("Respond with a JSON array of relevant UIDs only.")
    return "\n".join(parts)


def _format_due_date(value):
    if not value:
        return "none"
    # date/datetime from the DB, or an already-formatted string in tests.
    return value.strftime("%Y-%m-%d") if hasattr(value, "strftime") else str(value)


def _build_reconcile_prompt(current_items, relevant_emails, today=None, timezone_name=None):
    """Build the reconcile prompt with full email bodies for relevant emails only.

    ``timezone_name`` is the timezone chosen for this cycle (it may come
    from the user's Roundcube preferences, not just the TIMEZONE env
    var) and is printed in the prompt; it defaults to the explicit env
    var, else UTC.
    """
    if timezone_name:
        tz_label = timezone_name
    else:
        tz_label = (Config.TIMEZONE or "").strip() or "UTC"
    if today is None:
        today = today_in_timezone(timezone_name)
    # Accept a datetime for convenience in tests/callers.
    if isinstance(today, datetime):
        today = today.date()

    parts = [
        f"Today's date is {today.isoformat()} ({today.strftime('%A')}), "
        f"timezone {tz_label}.",
        "Resolve relative dates in each email against that email's own date.",
        "",
    ]

    if current_items:
        parts.append("CURRENT TRACKED ITEMS:")
        for item in current_items:
            parts.append(
                f"[id={item['id']}] {item['title']} | due_date={_format_due_date(item.get('due_date'))} | "
                f"bucket={item.get('due_bucket', 'other')} | "
                f"source={item.get('source_subject') or 'unknown'}"
            )
            if item.get("description"):
                parts.append(f"  desc: {item['description']}")
    else:
        parts.append("CURRENT TRACKED ITEMS: (none)")

    parts.append("")
    parts.append("RELEVANT NEW EMAILS:")
    for email in relevant_emails:
        date_str = email["date"].strftime("%Y-%m-%d %H:%M") if email.get("date") else "unknown"
        parts.append(f"--- UID: {email['uid']} | From: {email['sender']} | Date: {date_str} | Subject: {email['subject']} ---")
        parts.append(email["body"])
        parts.append("")

    parts.append("What actions should be taken? Respond with JSON only.")
    return "\n".join(parts)


def _parse_json_list(content, what):
    """Parse an LLM response that must be a JSON array.

    Raises LLMResponseError on invalid JSON or a non-list top level, so the
    caller fails the run and retries the same emails next cycle instead of
    silently treating a broken response as "nothing to do". A valid []
    returns [].
    """
    content = _strip_code_fences(content or "")
    try:
        result = json.loads(content)
    except json.JSONDecodeError as e:
        log.error("Failed to parse %s response as JSON: %s | response: %s",
                  what, e, content[:200])
        raise LLMResponseError(f"Invalid JSON in {what} response: {e}") from e
    if not isinstance(result, list):
        log.error("Expected a JSON array for %s response, got %s: %s",
                  what, type(result).__name__, content[:200])
        raise LLMResponseError(
            f"{what} response is not a JSON array (got {type(result).__name__})"
        )
    return result


def _parse_uid_list(content):
    """Parse LLM response as a list of UID strings."""
    return [str(uid) for uid in _parse_json_list(content, "triage")]


def _parse_actions(content):
    """Parse LLM response into a list of action dicts."""
    return _parse_json_list(content, "reconcile")


def _strip_code_fences(content):
    """Strip markdown code fences if present."""
    content = content.strip()
    if content.startswith("```"):
        lines = content.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        content = "\n".join(lines)
    return content
