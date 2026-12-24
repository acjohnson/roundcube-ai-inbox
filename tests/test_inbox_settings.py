"""Unit tests for the plugin ai_inbox_settings preference contract.

Covers each documented value, the documented defaults for missing or
invalid keys, PHP-list-shaped values (dicts with integer keys), and the
always/never rule semantics (see plugin README "Preferences").
"""

import pytest

from inbox_settings import matched_rule, parse_settings, rule_matches


def test_defaults_when_unset():
    for raw in (None, {}, "garbage", 42, []):
        settings = parse_settings(raw, "INBOX")
        assert settings.folders == ["INBOX"]
        assert settings.alerts == "all"
        assert settings.ci == "main"
        assert settings.unsure == "review"
        assert settings.always == []
        assert settings.never == []
        assert settings.instructions == ""


def test_default_folder_comes_from_caller():
    assert parse_settings({}, "Archive").folders == ["Archive"]


@pytest.mark.parametrize("key,allowed", [
    ("alerts", ["all", "warning", "critical", "none"]),
    ("ci", ["main", "all", "none"]),
    ("unsure", ["review", "track", "skip"]),
])
def test_each_documented_value_is_accepted(key, allowed):
    defaults = {"alerts": "all", "ci": "main", "unsure": "review"}
    for value in allowed:
        settings = parse_settings({key: value}, "INBOX")
        assert getattr(settings, key) == value
    # ...and an unknown value falls back to the documented default.
    settings = parse_settings({key: "bogus"}, "INBOX")
    assert getattr(settings, key) == defaults[key]


def test_enum_values_are_case_insensitive_and_trimmed():
    settings = parse_settings(
        {"alerts": " Critical ", "ci": "ALL", "unsure": "Skip"}, "INBOX")
    assert settings.alerts == "critical"
    assert settings.ci == "all"
    assert settings.unsure == "skip"


def test_folders_list_and_php_dict_list():
    settings = parse_settings({"folders": ["INBOX", "Alert"]}, "INBOX")
    assert settings.folders == ["INBOX", "Alert"]

    # PHP lists arrive as dicts with integer keys, possibly unordered.
    settings = parse_settings({"folders": {1: "Alert", 0: "INBOX"}}, "INBOX")
    assert settings.folders == ["INBOX", "Alert"]

    # UTF-8 folder names survive, blanks are dropped.
    settings = parse_settings(
        {"folders": {0: "Gesendet", 1: "  ", 2: "Entwürfe"}}, "INBOX")
    assert settings.folders == ["Gesendet", "Entwürfe"]


def test_folders_all_blank_or_missing_falls_back_to_default():
    assert parse_settings({"folders": []}, "INBOX").folders == ["INBOX"]
    assert parse_settings({"folders": {0: " "}}, "INBOX").folders == ["INBOX"]
    assert parse_settings({"folders": None}, "INBOX").folders == ["INBOX"]


def test_always_never_lists_and_php_dicts():
    settings = parse_settings(
        {"always": {0: "boss@example.com", 1: "invoice | payment"},
         "never": ["newsletter"]},
        "INBOX")
    assert settings.always == ["boss@example.com", "invoice | payment"]
    assert settings.never == ["newsletter"]
    # Blank rules are ignored.
    settings = parse_settings({"always": ["", "  ", "x"]}, "INBOX")
    assert settings.always == ["x"]


def test_instructions_text_kept_verbatim():
    settings = parse_settings(
        {"instructions": "Flag anything from the school.\nIgnore games."},
        "INBOX")
    assert settings.instructions == \
        "Flag anything from the school.\nIgnore games."


def test_non_string_scalars_do_not_raise():
    settings = parse_settings(
        {"alerts": 5, "ci": None, "unsure": ["track"],
         "instructions": 123, "folders": "INBOX"},
        "INBOX")
    assert settings.alerts == "all"
    assert settings.ci == "main"
    assert settings.unsure == "review"
    assert settings.instructions == "123"
    assert settings.folders == ["INBOX"]


# --- Rules ------------------------------------------------------------------

def test_rule_matches_sender_or_subject_case_insensitively():
    assert rule_matches("boss", "Boss <boss@example.com>", "Hello")
    assert rule_matches("BOSS", "someone@x", "from the boss")
    assert not rule_matches("boss", "someone@x", "Hello")


def test_rule_pipe_means_sender_and_subject():
    rule = "alerts@bank.example | payment"
    assert rule_matches(rule, "Alerts <alerts@bank.example>",
                        "Payment failed")
    # Sender alone is not enough...
    assert not rule_matches(rule, "Alerts <alerts@bank.example>",
                            "Statement ready")
    # ...and neither is the subject alone.
    assert not rule_matches(rule, "Other <o@x>", "Payment failed")


def test_rule_empty_never_matches():
    assert not rule_matches("", "Boss <b@x>", "boss")
    assert not rule_matches("   ", "Boss <b@x>", "boss")
    assert not rule_matches("| payment", "Alerts <a@x>", "payment")
    assert not rule_matches("alerts |", "alerts@x", "anything")


def test_matched_rule_returns_first_match_stripped():
    rules = ["newsletter", " boss "]
    assert matched_rule(rules, "someone@x", "the boss emailed") == "boss"
    assert matched_rule(rules, "someone@x", "nothing here") is None
    assert matched_rule([], "someone@x", "boss") is None
    assert matched_rule(None, "someone@x", "boss") is None
