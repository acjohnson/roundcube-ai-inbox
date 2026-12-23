import json
import logging
import time

import requests

from config import Config

log = logging.getLogger(__name__)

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
- due_bucket must be one of: "today", "tomorrow", "this_week", "other"
- Be concise in titles (under 80 chars). Use description for details.
- If an email cancels or reschedules something, cancel the old item and add the new one.
- Respond ONLY with a JSON array. No markdown, no explanation.

JSON format:
[
  {"op": "add", "title": "...", "description": "...", "due_bucket": "today", "source_uid": "...", "source_subject": "..."},
  {"op": "update", "item_id": 1, "title": "...", "description": "...", "due_bucket": "tomorrow"},
  {"op": "cancel", "item_id": 2},
  {"op": "complete", "item_id": 3}
]

If there are no changes, respond with an empty array: []"""


def call_llm(current_items, new_emails):
    """Multi-pass LLM call: triage then reconcile."""
    if not new_emails:
        return []

    # Pass 1: Triage — identify relevant emails
    relevant_emails = _triage(new_emails)
    log.info("Triage: %d/%d emails relevant", len(relevant_emails), len(new_emails))

    if not relevant_emails:
        return []

    # Pass 2: Reconcile — produce actions from relevant emails
    actions = _reconcile(current_items, relevant_emails)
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


def _reconcile(current_items, relevant_emails):
    """Pass 2: Ask LLM to reconcile items based on relevant emails."""
    user_prompt = _build_reconcile_prompt(current_items, relevant_emails)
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


def _build_reconcile_prompt(current_items, relevant_emails):
    """Build the reconcile prompt with full email bodies for relevant emails only."""
    parts = []

    if current_items:
        parts.append("CURRENT TRACKED ITEMS:")
        for item in current_items:
            parts.append(
                f"[id={item['id']}] {item['title']} | bucket={item['due_bucket']} | "
                f"source={item.get('source_subject', 'unknown')}"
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


def _parse_uid_list(content):
    """Parse LLM response as a list of UID strings."""
    content = _strip_code_fences(content)
    try:
        result = json.loads(content)
        if isinstance(result, list):
            return [str(uid) for uid in result]
        return []
    except json.JSONDecodeError:
        log.warning("Failed to parse triage response: %s", content[:200])
        return []


def _parse_actions(content):
    """Parse LLM response into a list of action dicts."""
    content = _strip_code_fences(content)
    try:
        actions = json.loads(content)
        if isinstance(actions, list):
            return actions
        return []
    except json.JSONDecodeError:
        log.warning("Failed to parse LLM response as JSON: %s", content[:200])
        return []


def _strip_code_fences(content):
    """Strip markdown code fences if present."""
    content = content.strip()
    if content.startswith("```"):
        lines = content.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        content = "\n".join(lines)
    return content
