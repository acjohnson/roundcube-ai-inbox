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

    Post-baseline the search is by UID watermark + processed-filter (see
    below), so a backlog larger than MAX drains oldest-first over
    successive runs: processed grows 1,2 -> 3,4 -> 5.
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

    # Post-baseline search walks UID windows from just above the watermark
    # (newest processed UID, 3) up to UIDNEXT-1 (10) instead of one giant
    # SEARCH ALL.
    assert fake_imap.search_calls == [["UID", "4:10"]]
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


def test_windowed_search_stops_at_limit(fake_imap, monkeypatch):
    """Windows ascend from the baseline and stop once MAX is collected --
    no need to scan the rest of a huge folder."""
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 3)
    monkeypatch.setattr(imap_client, "_UID_WINDOW", 4)
    fake_imap.reset(list(range(1, 21)))

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids={"2"})

    assert _uids(emails) == ["3", "4", "5"]
    assert fake_imap.search_calls == [["UID", "3:6"]]  # first window above watermark


def test_windowed_search_skips_empty_windows(fake_imap, monkeypatch):
    """An entirely deleted UID range must not end the scan: windows run
    to UIDNEXT, so mail beyond the gap is still found."""
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    monkeypatch.setattr(imap_client, "_UID_WINDOW", 4)
    fake_imap.reset([1, 2, 90, 91])

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids={"1"})

    assert _uids(emails) == ["2", "90", "91"]
    assert fake_imap.search_calls[0] == ["UID", "2:5"]
    assert ["UID", "90:91"] in fake_imap.search_calls  # gap windows searched past


def test_windowed_search_falls_back_to_all_without_uidnext(fake_imap, monkeypatch):
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset([1, 2, 3, 4, 5])
    fake_imap.folder_status_error = RuntimeError("STATUS unsupported")

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids={"1"})

    assert _uids(emails) == ["2", "3", "4", "5"]
    assert fake_imap.search_calls == [["ALL"]]


def test_holes_below_watermark_stay_out_of_scope(fake_imap, monkeypatch):
    """Unprocessed mail at/below the newest processed UID (the watermark)
    is history, not backlog -- e.g. gaps left by years of lookback-window
    imports. Only new arrivals above the watermark are fetched, so a
    long-lived mailbox does not get imported wholesale."""
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset(list(range(1, 11)))

    emails = imap_client.fetch_new_emails(SINCE, exclude_uids={"2", "5"})

    assert _uids(emails) == ["6", "7", "8", "9", "10"]  # holes 1,3,4 skipped
    assert fake_imap.search_calls == [["UID", "6:10"]]

    # Watermark at the newest UID in the folder: nothing new.
    assert imap_client.fetch_new_emails(SINCE, exclude_uids={"8", "9", "10"}) == []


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


def test_parse_email_extracts_message_id_trimmed_with_brackets():
    from tests.conftest import make_raw_email

    raw = make_raw_email(9, message_id="<abc.123@mail.example>")
    email = imap_client._parse_email({9: {1: raw}}, 9)
    assert email["message_id"] == "<abc.123@mail.example>"

    # No Message-ID header at all -> None (moved-email dedup skipped).
    email = imap_client._parse_email({9: {1: make_raw_email(9)}}, 9)
    assert email["message_id"] is None


def test_fetch_new_emails_stamps_folder_and_honours_limit(fake_imap, monkeypatch):
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 10)
    fake_imap.reset([1, 2, 3])

    emails = imap_client.fetch_new_emails(
        SINCE, exclude_uids=set(), folder="Alert", limit=2)

    assert _uids(emails) == ["1", "2"]  # oldest first, capped at the limit
    assert all(e["folder"] == "Alert" for e in emails)
    assert fake_imap.select_calls == [("Alert", True)]


def test_parse_email_no_bytes_returns_placeholder_not_unbound():
    # Regression: locals could be referenced before assignment when a
    # fetch result contained no bytes parts.
    for data in ({}, None, {7: {}}, {7: {1: "not-bytes"}}, {7: {1: None}}):
        email = imap_client._parse_email(data, 7)
        assert email == {"uid": "7", "subject": "", "sender": "",
                         "date": None, "body": "", "message_id": None,
                         "delivery": None}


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


def test_fetch_email_headers_batches_peek_and_readonly(fake_imap):
    fake_imap.reset([101, 102, 103])
    fake_imap.messages[101] = (
        b"Subject: Hello 101\r\nFrom: Alice <a@example.com>\r\n\r\nBody\r\n")
    fake_imap.messages[102] = (
        b"Subject: Hello 102\r\nFrom: Bob <b@example.com>\r\n\r\nBody\r\n")

    headers = imap_client.fetch_email_headers([101, 999, 102], batch_size=2)

    # 999 is gone from the mailbox: absent, not a mismatch.
    assert headers == {
        "101": {"subject": "Hello 101", "sender": "Alice <a@example.com>"},
        "102": {"subject": "Hello 102", "sender": "Bob <b@example.com>"},
    }
    # Batched (2 + 1), headers-only via BODY.PEEK (does not mark read),
    # on a readonly folder selection.
    assert fake_imap.fetch_calls == [
        ([101, 999], ["BODY.PEEK[HEADER]"]),
        ([102], ["BODY.PEEK[HEADER]"]),
    ]
    assert fake_imap.select_calls == [("INBOX", True)]


def test_fetch_email_headers_parsed_same_way_as_stored(fake_imap):
    fake_imap.reset([55])
    raw = (b"Subject: =?UTF-8?Q?Caf=C3=A9?= meeting\r\n"
           b"From: =?UTF-8?Q?J=C3=BCrgen?= <j@example.com>\r\n\r\nBody\r\n")
    fake_imap.messages[55] = raw
    stored = imap_client._parse_email({55: {1: raw}}, 55)
    headers = imap_client.fetch_email_headers([55])
    assert headers["55"] == {"subject": stored["subject"], "sender": stored["sender"]}
    assert "Café" in headers["55"]["subject"]


def test_fetch_email_headers_empty_uids_no_imap(fake_imap):
    assert imap_client.fetch_email_headers([]) == {}
    assert fake_imap.fetch_calls == []


def test_fetch_email_headers_dedupes_and_invalid_batch_size(fake_imap):
    fake_imap.reset([1, 2])
    headers = imap_client.fetch_email_headers([1, 1, "2", 1], batch_size=0)
    assert set(headers) == {"1", "2"}
    assert fake_imap.fetch_calls == [([1, "2"], ["BODY.PEEK[HEADER]"])]


# --- Delivery checks (SpamAssassin / authentication) -------------------------

def _raw_with_headers(*lines):
    return ("\r\n".join(lines) + "\r\n\r\nbody text\r\n").encode()


def _parsed_delivery(raw):
    return imap_client._parse_email({9: {1: raw}}, 9)["delivery"]


def test_parse_email_extracts_spamassassin_status():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alert <alert@acme.example>",
        "Subject: Hi",
        "X-Spam-Status: Yes, score=6.6 required=5.0 "
        "tests=DKIM_SIGNED,DKIM_VALID,EMPTY_MESSAGE "
        "autolearn=disabled version=4.0.3",
    ))
    assert delivery["spam_score"] == 6.6
    assert delivery["spam_required"] == 5.0
    assert delivery["spam_flagged"] is True
    assert delivery["spam_tests"] == ["DKIM_SIGNED", "DKIM_VALID",
                                      "EMPTY_MESSAGE"]
    assert delivery["sender_address"] == "alert@acme.example"


def test_parse_email_spam_status_folded_tests_list():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alert <alert@acme.example>",
        "Subject: Hi",
        "X-Spam-Status: No, score=1.3 required=5.0 tests=AAA,BBB,\r\n"
        "\tCCC,DDD autolearn=no version=4.0.3",
    ))
    assert delivery["spam_score"] == 1.3
    assert delivery["spam_tests"] == ["AAA", "BBB", "CCC", "DDD"]
    assert "spam_flagged" not in delivery


def test_parse_email_authentication_results_ignores_arc_comments():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: News <news@acme.example>",
        "Subject: Hi",
        "Authentication-Results: mx.example; "
        "dkim=pass header.i=@acme.example header.s=a; "
        "dkim=pass header.i=@amazonses.com header.s=b; "
        "arc=pass (i=2 spf=fail spfdomain=evil.example "
        "dkim=fail dmarc=fail fromdomain=acme.example); "
        "spf=pass (mx: domain ok) smtp.mailfrom=<x@acme.example>; "
        "dmarc=pass (p=reject) header.from=acme.example",
    ))
    assert delivery["spf"] == "pass"       # top-level, not the ARC one
    assert delivery["dmarc"] == "pass"     # top-level, not the ARC one
    assert delivery["dkim"] == ["pass", "pass"]


def test_parse_email_forged_headers_below_real_ones_ignored():
    """Servers prepend their own headers, so a sender-forged
    X-Spam-Status / Authentication-Results sits *below* the real
    ones in the message and must not win."""
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alert <alert@acme.example>",
        "Subject: Hi",
        "X-Spam-Status: Yes, score=9.9 required=5.0 tests=EVIL autolearn=no",
        "Authentication-Results: mx.example; dmarc=fail header.from=acme.example",
        "X-Spam-Status: No, score=0.1 required=5.0 tests= autolearn=ham",
        "Authentication-Results: mx.example; spf=pass; dmarc=pass",
    ))
    assert delivery["spam_score"] == 9.9
    assert delivery["spam_tests"] == ["EVIL"]
    assert delivery["dmarc"] == "fail"
    assert "spf" not in delivery


def test_parse_email_received_spf_fallback():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alert <alert@acme.example>",
        "Subject: Hi",
        "Received-SPF: fail (domain of alert@acme.example does not "
        "designate the sender) client-ip=203.0.113.9",
    ))
    assert delivery["spf"] == "fail"
    # Authentication-Results wins over Received-SPF when both exist.
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alert <alert@acme.example>",
        "Subject: Hi",
        "Authentication-Results: mx.example; spf=pass smtp.mailfrom=<x@acme.example>",
        "Received-SPF: fail (stale hop) client-ip=203.0.113.9",
    ))
    assert delivery["spf"] == "pass"


def test_parse_email_reply_to_domain_mismatch():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alice <alice@acme.example>",
        "Reply-To: Help Desk <help@evil.example>",
        "Subject: Hi",
    ))
    assert delivery["reply_to"] == "help@evil.example"
    assert delivery["reply_to_differs"] is True

    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alice <alice@acme.example>",
        "Reply-To: Alice <alice@acme.example>",
        "Subject: Hi",
    ))
    assert delivery["reply_to"] == "alice@acme.example"
    assert "reply_to_differs" not in delivery


def test_parse_email_reply_to_subdomains_and_lookalikes():
    """Equal domains and subdomains of each other (either way
    round) are related -- GitHub replies from reply.github.com --
    while lookalikes sharing a suffix/prefix on no dot boundary
    (evilgithub.com, github.com.evil.test) are unrelated."""
    def differs(from_header, reply_to_header):
        delivery = _parsed_delivery(_raw_with_headers(
            f"From: {from_header}",
            f"Reply-To: {reply_to_header}",
            "Subject: Hi",
        ))
        return delivery.get("reply_to_differs", False)

    # Subdomain either way round: related, no flag.
    assert not differs("GitHub <notifications@github.com>",
                       "GitHub <reply+x@reply.github.com>")
    assert not differs("GitHub <reply+x@reply.github.com>",
                       "GitHub <notifications@github.com>")
    assert not differs("Alice <alice@mail.acme.example>",
                       "Alice <alice@acme.example>")
    # Lookalikes on no dot boundary: unrelated, flagged.
    assert differs("GitHub <notifications@github.com>",
                   "Evil <x@evilgithub.com>")
    assert differs("GitHub <notifications@github.com>",
                   "Evil <x@github.com.evil.test>")
    assert differs("Evil <x@github.com.evil.test>",
                   "GitHub <notifications@github.com>")


def test_parse_email_x_spam_score_fallback():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alert <alert@acme.example>",
        "Subject: Hi",
        "X-Spam-Score: 3.25",
        "X-Spam-Flag: YES",
    ))
    assert delivery["spam_score"] == 3.25
    assert delivery["spam_flagged"] is True


def test_parse_email_no_delivery_headers():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Bob <bob@acme.example>",
        "Subject: Hi",
    ))
    assert delivery is None


def test_parse_email_malformed_spam_headers_tolerated():
    delivery = _parsed_delivery(_raw_with_headers(
        "From: Alert <alert@acme.example>",
        "Subject: Hi",
        "X-Spam-Status: score=banana required=whoknows tests=",
        "X-Spam-Score: not-a-number",
    ))
    assert delivery is None
