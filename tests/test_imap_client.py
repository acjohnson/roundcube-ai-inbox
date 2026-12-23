from datetime import datetime, timezone

import imap_client
from config import Config

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _uids(emails):
    return [e["uid"] for e in emails]


def test_oldest_unprocessed_first_when_more_than_max(fake_imap, monkeypatch):
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 3)
    fake_imap.reset(list(range(1, 11)))

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids=set())
    assert _uids(emails) == ["1", "2", "3"]  # oldest, not newest


def test_backlog_drains_oldest_first_over_runs(fake_imap, monkeypatch):
    """Regression: old code took the newest MAX first, then filtered.

    Post-baseline the search is ALL + processed-filter (see below), so a
    backlog larger than MAX drains oldest-first over successive runs:
    processed grows 1,2 -> 3,4 -> 5.
    """
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 2)
    fake_imap.reset([1, 2, 3, 4, 5])

    processed = {"1"}
    first = imap_client.fetch_new_emails(SINCE, exclude_uids=processed)
    assert _uids(first) == ["2", "3"]
    processed |= {e["uid"] for e in first}
    second = imap_client.fetch_new_emails(SINCE, exclude_uids=processed)
    assert _uids(second) == ["4", "5"]


def test_aged_out_backlog_not_stranded_by_lookback(fake_imap, monkeypatch):
    """Mail that arrived after the first-run baseline but is now older
    than LOOKBACK_DAYS must still be fetched (UID search, not SINCE)."""
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 5)
    fake_imap.reset(list(range(1, 11)))
    fake_imap.since_min_uid = 9  # a SINCE search would only return 9, 10

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids={"1", "2", "3"})

    assert fake_imap.search_calls == [["ALL"]]
    assert _uids(emails) == ["4", "5", "6", "7", "8"]  # aged backlog, oldest first


def test_first_run_uses_lookback_window_as_baseline(fake_imap, monkeypatch):
    """No processed mail yet: SINCE window only, so a brand-new worker
    does not import the folder's entire history. The oldest UID returned
    by that window becomes the baseline for later runs."""
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset(list(range(1, 11)))
    fake_imap.since_min_uid = 8

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids=set())

    assert fake_imap.search_calls[0][0] == "SINCE"
    assert _uids(emails) == ["8", "9", "10"]


def test_pre_baseline_uids_stay_out_of_scope(fake_imap, monkeypatch):
    """UIDs older than the oldest processed UID predate the first-run
    baseline window and are intentionally never fetched."""
    fake_imap.reset(list(range(1, 11)))
    emails = imap_client.fetch_new_emails(SINCE, exclude_uids={"8", "9", "10"})
    assert emails == []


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
    assert email["date"] is not None


def test_parse_email_no_bytes_returns_placeholder_not_unbound():
    # Regression: locals could be referenced before assignment when a
    # fetch result contained no bytes parts.
    for data in ({}, None, {7: {}}, {7: {1: "not-bytes"}}, {7: {1: None}}):
        email = imap_client._parse_email(data, 7)
        assert email == {"uid": "7", "subject": "", "sender": "",
                         "date": None, "body": ""}


def test_empty_message_is_returned_not_dropped(fake_imap, monkeypatch):
    """An empty/unparseable message must not stall the queue: it is
    returned (ready to be triaged and recorded processed), not dropped."""
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset([1, 2])
    fake_imap.messages[1] = b"From: a@example.com\r\n\r\n\r\n"
    emails = imap_client.fetch_new_emails(SINCE, exclude_uids=set())
    assert _uids(emails) == ["1", "2"]
    assert emails[0]["subject"] == ""


def test_parse_email_html_only_body():
    raw = (b"Subject: Hi\r\nFrom: a@example.com\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n"
           b"<html><body><p>Hello there</p></body></html>\r\n")
    email = imap_client._parse_email({9: {1: raw}}, 9)
    assert email["subject"] == "Hi"
    assert "Hello there" in email["body"]


def test_parse_email_strips_uid_prefix():
    from tests.conftest import make_raw_email

    raw = b"[UID 9] " + make_raw_email(9)
    email = imap_client._parse_email({9: {1: raw}}, 9)
    assert email["subject"] == "Email 9"
