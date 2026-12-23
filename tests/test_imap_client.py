from datetime import datetime, timezone

import imap_client
from config import Config

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _uids(emails):
    return [e["uid"] for e in emails]


def test_backlog_newest_processed_does_not_block_older(fake_imap, monkeypatch):
    """Regression: old code took the newest MAX first, then filtered.

    With UIDs 1..10, MAX=5 and the newest 5 already processed, the old
    code selected [6..10], filtered them all out, and never reached 1..5.
    Filtering first must return the oldest unprocessed [1..5].
    """
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 5)
    fake_imap.reset(list(range(1, 11)))

    emails = imap_client.fetch_new_emails(
        SINCE, exclude_uids={"6", "7", "8", "9", "10"}
    )
    assert _uids(emails) == ["1", "2", "3", "4", "5"]


def test_oldest_unprocessed_first_when_more_than_max(fake_imap, monkeypatch):
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 3)
    fake_imap.reset(list(range(1, 11)))

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids=set())
    assert _uids(emails) == ["1", "2", "3"]  # oldest, not newest


def test_exclude_uids_accepts_ints_and_strs(fake_imap, monkeypatch):
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset([1, 2, 3])

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids={1, "2"})
    assert _uids(emails) == ["3"]


def test_no_uids_returns_empty(fake_imap):
    fake_imap.reset([])
    assert imap_client.fetch_new_emails(SINCE, exclude_uids=set()) == []


def test_all_processed_returns_empty(fake_imap, monkeypatch):
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset([1, 2])
    assert imap_client.fetch_new_emails(SINCE, exclude_uids={"1", "2"}) == []


def test_fetched_email_fields(fake_imap, monkeypatch):
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset([42])
    (email,) = imap_client.fetch_new_emails(SINCE, exclude_uids=set())
    assert email["uid"] == "42"
    assert email["subject"] == "Email 42"
    assert "Body of email 42" in email["body"]
