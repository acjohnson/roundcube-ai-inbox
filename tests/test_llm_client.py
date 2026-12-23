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
