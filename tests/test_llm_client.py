from datetime import date

import pytest

import llm_client
from llm_client import LLMResponseError


@pytest.mark.parametrize("bad", [
    "not json at all",
    "",
    "{",
    '["123",',                      # truncated
    '{"uids": ["1"]}',              # object, not a list
    '"123"',                        # string, not a list
    "123",                          # number, not a list
    "null",
    "```\nnot json\n```",
])
def test_parse_uid_list_raises_on_invalid(bad):
    with pytest.raises(LLMResponseError):
        llm_client._parse_uid_list(bad)


@pytest.mark.parametrize("bad", [
    "not json at all",
    "",
    '{"op": "add"}',                # object, not a list
    "42",
])
def test_parse_actions_raises_on_invalid(bad):
    with pytest.raises(LLMResponseError):
        llm_client._parse_actions(bad)


def test_parse_valid_empty_list_is_success():
    # A valid [] means "nothing to do" and must NOT raise: those emails
    # count as processed.
    assert llm_client._parse_uid_list("[]") == []
    assert llm_client._parse_actions("[]") == []


def test_parse_uid_list_coerces_to_str():
    assert llm_client._parse_uid_list('["123", 456]') == ["123", "456"]


def test_parse_actions_returns_list_verbatim():
    # Element-level validation happens when applying actions; a list of
    # non-dicts parses fine here and its entries are skipped later.
    assert llm_client._parse_actions('[{"op": "add"}, "junk"]') == [{"op": "add"}, "junk"]


def test_parse_strips_code_fences():
    assert llm_client._parse_actions('```json\n[{"op": "cancel", "item_id": 1}]\n```') == [
        {"op": "cancel", "item_id": 1}
    ]


def test_reconcile_system_prompt_asks_for_due_date_not_bucket():
    prompt = llm_client.RECONCILE_SYSTEM_PROMPT
    assert "YYYY-MM-DD" in prompt
    assert '"due_date"' in prompt
    assert "due_bucket must be" not in prompt
    # Relative dates are resolved against each email's own date.
    assert "against THAT EMAIL'S date" in prompt


def test_build_reconcile_prompt_includes_today_and_due_date():
    today = date(2026, 1, 15)  # a Thursday
    items = [{
        "id": 7, "title": "Dentist", "description": "Bring card",
        "due_bucket": "this_week", "due_date": date(2026, 1, 17),
        "source_subject": "Appointment",
    }]
    emails = [{
        "uid": "100", "sender": "S <s@x>", "subject": "Party",
        "date": None, "body": "Party tomorrow!",
    }]
    prompt = llm_client._build_reconcile_prompt(items, emails, today=today)
    assert "2026-01-15" in prompt
    assert "Thursday" in prompt
    assert "due_date=2026-01-17" in prompt
    assert "[id=7] Dentist" in prompt
    assert "UID: 100" in prompt


def test_build_reconcile_prompt_undated_item_shows_none():
    prompt = llm_client._build_reconcile_prompt(
        [{"id": 1, "title": "Legacy", "due_bucket": "today", "due_date": None}],
        [], today=date(2026, 1, 15),
    )
    assert "due_date=none" in prompt


def _fake_chat_factory(valid=True):
    def fake_chat(system_prompt, user_prompt):
        if "triage assistant" in system_prompt:
            return '["100"]' if valid else "this is not json"
        return '[{"op": "add", "title": "Party", "due_date": "2026-01-16", "source_uid": "100"}]' \
            if valid else "also not json"
    return fake_chat


def test_call_llm_invalid_triage_json_raises(monkeypatch):
    monkeypatch.setattr(llm_client, "_chat", _fake_chat_factory(valid=False))
    with pytest.raises(LLMResponseError):
        llm_client.call_llm([], [{"uid": "100", "sender": "", "subject": "",
                                   "date": None, "body": "x"}])


def test_call_llm_valid_flow(monkeypatch):
    monkeypatch.setattr(llm_client, "_chat", _fake_chat_factory(valid=True))
    email = {"uid": "100", "sender": "", "subject": "Party", "date": None, "body": "x"}
    actions = llm_client.call_llm([], [email], today=date(2026, 1, 15))
    assert actions == [{"op": "add", "title": "Party",
                        "due_date": "2026-01-16", "source_uid": "100"}]


def test_call_llm_no_relevant_emails_is_empty_success(monkeypatch):
    monkeypatch.setattr(llm_client, "_chat", lambda s, u: "[]")
    email = {"uid": "100", "sender": "", "subject": "Promo", "date": None, "body": "x"}
    assert llm_client.call_llm([], [email]) == []


def test_build_reconcile_prompt_uses_chosen_timezone_not_env(monkeypatch):
    # The chosen timezone may come from Roundcube preferences; the prompt
    # must print it, not the (possibly unset/different) TIMEZONE env var.
    monkeypatch.setattr("config.Config.TIMEZONE", "America/Chicago")
    prompt = llm_client._build_reconcile_prompt(
        [], [], today=date(2026, 1, 15), timezone_name="Europe/Paris")
    assert "timezone Europe/Paris" in prompt
    assert "timezone America/Chicago" not in prompt


def test_build_reconcile_prompt_today_computed_in_chosen_timezone(monkeypatch):
    seen = {}

    def fake_today(tz=None):
        seen["tz"] = tz
        return date(2026, 1, 15)

    monkeypatch.setattr(llm_client, "today_in_timezone", fake_today)
    prompt = llm_client._build_reconcile_prompt([], [], timezone_name="Asia/Tokyo")
    assert seen["tz"] == "Asia/Tokyo"
    assert "2026-01-15" in prompt
    assert "timezone Asia/Tokyo" in prompt


def test_call_llm_passes_timezone_to_reconcile(monkeypatch):
    email = {"uid": "100", "sender": "", "subject": "Party", "date": None, "body": "x"}
    seen = {}
    monkeypatch.setattr(llm_client, "_triage", lambda emails: emails)

    def fake_reconcile(items, emails, today=None, timezone_name=None):
        seen.update(today=today, timezone_name=timezone_name)
        return []

    monkeypatch.setattr(llm_client, "_reconcile", fake_reconcile)
    assert llm_client.call_llm([], [email], today=date(2026, 1, 15),
                               timezone_name="Pacific/Auckland") == []
    assert seen == {"today": date(2026, 1, 15), "timezone_name": "Pacific/Auckland"}
