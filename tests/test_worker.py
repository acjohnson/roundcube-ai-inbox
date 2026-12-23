"""Worker orchestration tests with IMAP/LLM/DB faked at the module seams.

These pin the ordering guarantees (resolve user -> recalc buckets -> fetch
-> LLM -> apply+record in one step) without needing MariaDB; the SQL
itself is covered against real MariaDB in test_db.py (CI service).
"""

from datetime import date, datetime, timezone

import pytest

import worker
from config import Config

TODAY = date(2026, 1, 15)
ALICE = 7


def make_email(uid):
    return {
        "uid": str(uid),
        "subject": f"Subject {uid}",
        "sender": "Sender <s@example.com>",
        "date": datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc),
        "body": f"Body {uid}",
    }


class FakeDB:
    def __init__(self):
        self.events = []
        self.processed = set()          # (user_id, folder, uid)
        self.items = [
            {"id": 11, "user_id": ALICE, "title": "Alice item",
             "due_bucket": "other", "due_date": None},
            {"id": 22, "user_id": 99, "title": "Someone else's item",
             "due_bucket": "other", "due_date": None},
        ]
        self.runs = {}
        self._next_run_id = 1
        self.resolve_result = ALICE
        self.resolve_error = None
        self.apply_error = None
        self.claimed = []
        self.prune_calls = []
        self.prune_error = None
        # Timezone / auto-backfill state
        self.preferences = {}
        self.null_counts = {"ai_inbox_emails": 0, "ai_inbox_items": 0, "ai_inbox_runs": 0}
        self.users_count = 2
        self.users_count_calls = 0
        self.null_folders = {}
        self.null_folders_calls = 0
        self.null_emails = []  # dicts: id/uid/subject/sender/folder

    # --- user resolution ---
    def resolve_roundcube_user_id(self):
        self.events.append("resolve")
        if self.resolve_error:
            raise self.resolve_error
        return self.resolve_result

    def prune_old_rows(self, user_id, *, runs_days=0, items_days=0, emails_days=0, today=None):
        self.events.append("prune")
        self.prune_calls.append({
            "user_id": user_id, "runs_days": runs_days,
            "items_days": items_days, "emails_days": emails_days, "today": today})
        if self.prune_error:
            raise self.prune_error
        return {"ai_inbox_runs": 0, "ai_inbox_items": 0, "ai_inbox_emails": 0}

    def claim_null_user_rows(self, user_id):
        self.events.append("claim")
        self.claimed.append(user_id)
        # Simulate the real claim: NULL emails become this user's
        # processed emails, and no NULL rows remain.
        for row in self.null_emails:
            self.processed.add((user_id, row.get("folder", "INBOX"), str(row["uid"])))
        self.null_emails = []
        self.null_folders = {}
        self.null_counts = {"ai_inbox_emails": 0, "ai_inbox_items": 0, "ai_inbox_runs": 0}
        return {"ai_inbox_emails": 0, "ai_inbox_items": 0, "ai_inbox_runs": 0,
                "deleted_duplicate_emails": 0}

    def get_user_preferences(self, user_id):
        self.events.append(("get_preferences", user_id))
        return dict(self.preferences)

    def null_user_row_counts(self):
        self.events.append("null_counts")
        return dict(self.null_counts)

    def count_roundcube_users(self):
        self.users_count_calls += 1
        return self.users_count

    def null_owner_email_folders(self):
        self.null_folders_calls += 1
        return dict(self.null_folders)

    def get_null_owner_emails(self, folder):
        return [dict(r) for r in self.null_emails if r.get("folder", "INBOX") == folder]

    # --- runs ---
    def start_run(self, user_id):
        self.events.append(("start_run", user_id))
        run_id = self._next_run_id
        self._next_run_id += 1
        self.runs[run_id] = {"user_id": user_id}
        return run_id

    def finish_run(self, run_id, emails_processed, counts, error=None, user_id=None):
        self.events.append(("finish_run", run_id, emails_processed, error))
        self.runs[run_id].update(
            emails_processed=emails_processed, counts=dict(counts), error=error
        )

    # --- processing ---
    def recalculate_due_buckets(self, user_id, today):
        self.events.append(("recalc", user_id, today))
        return 0

    def get_processed_uids(self, user_id, folder):
        self.events.append(("get_processed", user_id, folder))
        return {uid for (u, _f, uid) in self.processed if u == user_id}

    def get_active_items(self, user_id):
        self.events.append(("get_active_items", user_id))
        return [dict(i) for i in self.items
                if i["user_id"] == user_id]

    def record_email(self, *args, **kwargs):  # must NOT be used by worker now
        raise AssertionError("worker must not record emails outside the transaction")

    def apply_actions_and_record_emails(self, actions, emails, user_id, folder,
                                        valid_item_ids=None, batch_uids=None, today=None):
        self.events.append(("apply_and_record", actions, [e["uid"] for e in emails],
                            valid_item_ids, batch_uids, today))
        if self.apply_error:
            raise self.apply_error
        for e in emails:
            self.processed.add((user_id, folder, str(e["uid"])))
        return {"added": 1, "updated": 0, "cancelled": 0, "completed": 0}


@pytest.fixture()
def harness(monkeypatch):
    fake_db = FakeDB()
    state = {"emails": [], "fetch_error": None, "llm_actions": [], "llm_error": None,
             "llm_calls": [], "fetch_calls": [], "tz_calls": [],
             "header_map": {}, "header_error": None, "header_calls": []}

    monkeypatch.setattr(worker.db, "resolve_roundcube_user_id", fake_db.resolve_roundcube_user_id)
    monkeypatch.setattr(worker.db, "claim_null_user_rows", fake_db.claim_null_user_rows)
    monkeypatch.setattr(worker.db, "get_user_preferences", fake_db.get_user_preferences)
    monkeypatch.setattr(worker.db, "null_user_row_counts", fake_db.null_user_row_counts)
    monkeypatch.setattr(worker.db, "count_roundcube_users", fake_db.count_roundcube_users)
    monkeypatch.setattr(worker.db, "null_owner_email_folders", fake_db.null_owner_email_folders)
    monkeypatch.setattr(worker.db, "get_null_owner_emails", fake_db.get_null_owner_emails)
    monkeypatch.setattr(worker, "_last_timezone_choice", None)
    monkeypatch.setattr(worker, "_last_prune_date", None)
    monkeypatch.setattr(worker.db, "prune_old_rows", fake_db.prune_old_rows)
    monkeypatch.setattr(worker, "_last_auto_claim_skip_reason", None)
    monkeypatch.setattr(worker.db, "start_run", fake_db.start_run)
    monkeypatch.setattr(worker.db, "finish_run", fake_db.finish_run)
    monkeypatch.setattr(worker.db, "recalculate_due_buckets", fake_db.recalculate_due_buckets)
    monkeypatch.setattr(worker.db, "get_processed_uids", fake_db.get_processed_uids)
    monkeypatch.setattr(worker.db, "get_active_items", fake_db.get_active_items)
    monkeypatch.setattr(worker.db, "record_email", fake_db.record_email)
    monkeypatch.setattr(worker.db, "apply_actions_and_record_emails",
                        fake_db.apply_actions_and_record_emails)

    def fake_fetch(since, exclude_uids=None):
        state["fetch_calls"].append({"since": since, "exclude": exclude_uids})
        fake_db.events.append("fetch")
        if state["fetch_error"]:
            raise state["fetch_error"]
        # Respect the exclusion like the real fetch_new_emails does.
        exclude = {str(u) for u in (exclude_uids or set())}
        return [e for e in state["emails"] if str(e["uid"]) not in exclude]

    def fake_llm(current_items, new_emails, today=None, timezone_name=None):
        state["llm_calls"].append((current_items, new_emails, today, timezone_name))
        fake_db.events.append("llm")
        if state["llm_error"]:
            raise state["llm_error"]
        return state["llm_actions"]

    def fake_fetch_headers(uids, batch_size=100):
        state["header_calls"].append((list(uids), batch_size))
        fake_db.events.append("fetch_headers")
        if state["header_error"]:
            raise state["header_error"]
        wanted = {str(u) for u in uids}
        return {str(k): v for k, v in state["header_map"].items() if str(k) in wanted}

    def fake_today(tz=None):
        state["tz_calls"].append(tz)
        return TODAY

    monkeypatch.setattr(worker.imap_client, "fetch_new_emails", fake_fetch)
    monkeypatch.setattr(worker.imap_client, "fetch_email_headers", fake_fetch_headers)
    monkeypatch.setattr(worker.imap_client, "get_lookback_date",
                        lambda tz_name=None: datetime(2026, 1, 8, tzinfo=timezone.utc))
    monkeypatch.setattr(worker.llm_client, "call_llm", fake_llm)
    monkeypatch.setattr(worker, "today_in_timezone", fake_today)
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", "auto")
    monkeypatch.setattr(Config, "TIMEZONE", "")

    return fake_db, state


def _event_names(fake_db):
    return [e[0] if isinstance(e, tuple) else e for e in fake_db.events]


def test_unknown_user_does_not_process_mail(harness):
    fake_db, state = harness
    fake_db.resolve_result = None

    worker.run_once()

    assert state["fetch_calls"] == []
    assert state["llm_calls"] == []
    assert not any(isinstance(e, tuple) and e[0] == "start_run" for e in fake_db.events)


def test_resolve_db_error_does_not_process_mail(harness):
    fake_db, state = harness
    fake_db.resolve_error = RuntimeError("users table missing")

    worker.run_once()

    assert state["fetch_calls"] == []


def test_recalc_runs_before_fetch_and_on_no_emails(harness):
    fake_db, state = harness
    state["emails"] = []

    worker.run_once()

    names = _event_names(fake_db)
    assert names.index("recalc") < names.index("fetch")
    # successful empty cycle: run finished with no error and 0 processed
    finish = [e for e in fake_db.events if isinstance(e, tuple) and e[0] == "finish_run"]
    assert finish and finish[0][2] == 0 and finish[0][3] is None


def test_recalc_runs_even_when_imap_fails(harness):
    fake_db, state = harness
    state["fetch_error"] = RuntimeError("IMAP down")

    worker.run_once()

    names = _event_names(fake_db)
    assert "recalc" in names and names.index("recalc") < names.index("fetch")
    run = list(fake_db.runs.values())[0]
    assert "IMAP down" in run["error"]


def test_recalc_runs_even_when_llm_fails_and_emails_not_recorded(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100)]
    state["llm_error"] = RuntimeError("LLM outage")

    worker.run_once()

    assert "recalc" in _event_names(fake_db)
    assert fake_db.processed == set()  # retried next cycle
    run = list(fake_db.runs.values())[0]
    assert "LLM outage" in run["error"]
    assert run["emails_processed"] == 0


def test_emails_retried_after_llm_outage_then_succeed(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100)]
    state["llm_error"] = RuntimeError("outage")
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "due_date": "2026-01-16", "source_uid": "100"}
    ]

    worker.run_once()
    assert fake_db.processed == set()  # outage: nothing recorded

    state["llm_error"] = None
    worker.run_once()  # same email fetched again (still unprocessed at fetch time)

    assert fake_db.processed == {(ALICE, Config.IMAP_FOLDER, "100")}


def test_valid_empty_actions_count_emails_as_processed(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100), make_email(101)]
    state["llm_actions"] = []

    worker.run_once()

    assert fake_db.processed == {
        (ALICE, Config.IMAP_FOLDER, "100"),
        (ALICE, Config.IMAP_FOLDER, "101"),
    }
    run = list(fake_db.runs.values())[0]
    assert run["error"] is None and run["emails_processed"] == 2


def test_apply_failure_records_no_emails(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100)]
    fake_db.apply_error = RuntimeError("db exploded mid-transaction")

    worker.run_once()

    # Fake raises before recording, mirroring a rolled-back transaction.
    assert fake_db.processed == set()
    run = list(fake_db.runs.values())[0]
    assert "db exploded" in run["error"]


def test_only_this_users_items_sent_to_llm_and_validated(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100)]
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "due_date": "2026-01-16", "source_uid": "100"}
    ]

    worker.run_once()

    ((items_sent, _emails_sent, today_sent, tz_sent),) = state["llm_calls"]
    assert [i["id"] for i in items_sent] == [11]  # not user 99's item 22
    assert today_sent == TODAY
    assert tz_sent == "UTC"  # no explicit env, no preferences -> UTC

    apply_event = [e for e in fake_db.events
                   if isinstance(e, tuple) and e[0] == "apply_and_record"][0]
    _name, _actions, _uids, valid_item_ids, batch_uids, today_arg = apply_event
    assert valid_item_ids == {11}
    assert batch_uids == {"100"}
    assert today_arg == TODAY


def test_backfill_off_when_false(harness, monkeypatch):
    fake_db, _state = harness
    fake_db.null_counts = {"ai_inbox_emails": 1, "ai_inbox_items": 1, "ai_inbox_runs": 1}
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", "false")
    worker.run_once()
    assert fake_db.claimed == []
    assert fake_db.users_count_calls == 0


def test_backfill_on_when_true(harness, monkeypatch):
    fake_db, _state = harness
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", "true")
    worker.run_once()
    assert fake_db.claimed == [ALICE]
    # Claim happens before recalc so claimed items are in scope this cycle.
    names = _event_names(fake_db)
    assert names.index("claim") < names.index("recalc")


def test_backfill_mode_accepts_bool_overrides(harness, monkeypatch):
    fake_db, _state = harness
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", True)
    assert worker._backfill_mode() == "true"
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", False)
    assert worker._backfill_mode() == "false"
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", "auto")
    assert worker._backfill_mode() == "auto"


def _seed_null_emails(fake_db, rows, items=1, runs=1):
    fake_db.null_emails = rows
    fake_db.null_folders = {}
    for row in rows:
        folder = row.get("folder", "INBOX")
        fake_db.null_folders[folder] = fake_db.null_folders.get(folder, 0) + 1
    fake_db.null_counts = {
        "ai_inbox_emails": len(rows), "ai_inbox_items": items, "ai_inbox_runs": runs}


def test_auto_no_null_rows_is_cheap(harness):
    fake_db, state = harness
    worker.run_once()
    assert fake_db.claimed == []
    assert fake_db.users_count_calls == 0
    assert fake_db.null_folders_calls == 0
    assert state["header_calls"] == []


def test_auto_single_roundcube_user_claims_without_imap(harness, monkeypatch):
    fake_db, state = harness
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", "auto")
    fake_db.users_count = 1
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"}])
    state["emails"] = [make_email(100)]  # claimed email must not reprocess

    worker.run_once()

    assert fake_db.claimed == [ALICE]
    assert state["header_calls"] == []  # single-user path needs no IMAP check
    assert state["llm_calls"] == []     # claimed UID excluded via processed
    names = _event_names(fake_db)
    assert names.index("claim") < names.index("get_processed")


def test_auto_matching_mailbox_claims(harness, monkeypatch):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"},
        {"id": 2, "uid": "999", "subject": "Gone", "sender": "Gone <g@x>",
         "folder": "INBOX"},  # deleted from mailbox: neither match nor mismatch
        {"id": 3, "uid": "101", "subject": "", "sender": None,
         "folder": "INBOX"},  # both empty: neither, not fetched
    ])
    state["header_map"] = {"100": {"subject": "Subject 100",
                                   "sender": "Sender <s@example.com>"}}
    state["emails"] = [make_email(100), make_email(102)]

    worker.run_once()

    assert fake_db.claimed == [ALICE]
    # Only comparable rows are fetched (the both-empty row is not).
    assert state["header_calls"] == [(["100", "999"], 100)]
    # Claimed 100 is not processed again; only new 102 reaches the LLM.
    assert [e["uid"] for (_i, emails, _t, _tz) in state["llm_calls"] for e in emails] == ["102"]
    names = _event_names(fake_db)
    assert names.index("claim") < names.index("get_processed")


def test_auto_another_users_mailbox_claims_nothing(harness, caplog):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Alice only",
         "sender": "Alice <a@x>", "folder": "INBOX"}])
    state["header_map"] = {"100": {"subject": "Bob mail",
                                   "sender": "Bob <b@x>"}}

    with caplog.at_level("WARNING", logger="ai-inbox"):
        worker.run_once()

    assert fake_db.claimed == []
    assert "do not match the stored NULL-owner emails" in caplog.text
    assert "BACKFILL_NULL_USER_ROWS=true" in caplog.text  # how to override


def test_auto_mixed_match_and_mismatch_claims_nothing(harness):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"},
        {"id": 2, "uid": "101", "subject": "Stored 101",
         "sender": "Stored <s@x>", "folder": "INBOX"},
    ])
    state["header_map"] = {
        "100": {"subject": "Subject 100", "sender": "Sender <s@example.com>"},
        "101": {"subject": "Different", "sender": "Other <o@x>"},
    }
    worker.run_once()
    assert fake_db.claimed == []


def test_auto_deleted_only_claims_nothing(harness):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "999", "subject": "Gone", "sender": "Gone <g@x>",
         "folder": "INBOX"}])
    state["header_map"] = {}  # UID no longer in the mailbox
    worker.run_once()
    assert fake_db.claimed == []


def test_auto_other_folder_blocks_claim_without_imap(harness):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"}])
    fake_db.null_folders["Archive"] = 2
    fake_db.null_counts["ai_inbox_emails"] = 3
    state["header_map"] = {"100": {"subject": "Subject 100",
                                   "sender": "Sender <s@example.com>"}}
    worker.run_once()
    assert fake_db.claimed == []
    assert state["header_calls"] == []


def test_auto_imap_failure_fails_run_without_processing(harness):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"}])
    state["header_error"] = RuntimeError("IMAP down")
    state["emails"] = [make_email(100)]

    worker.run_once()

    assert fake_db.claimed == []
    assert state["fetch_calls"] == []  # never got to processing mail
    assert state["llm_calls"] == []
    run = list(fake_db.runs.values())[0]
    assert "IMAP down" in run["error"]


def test_auto_running_twice_claims_once_then_cheap(harness):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"}])
    state["header_map"] = {"100": {"subject": "Subject 100",
                                   "sender": "Sender <s@example.com>"}}
    state["emails"] = [make_email(100)]

    worker.run_once()
    assert fake_db.claimed == [ALICE]
    assert len(state["header_calls"]) == 1

    worker.run_once()  # no NULL rows remain: no claim, no IMAP header fetch
    assert fake_db.claimed == [ALICE]
    assert len(state["header_calls"]) == 1


def test_auto_skip_is_logged_once_across_runs(harness, caplog):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Alice only",
         "sender": "Alice <a@x>", "folder": "INBOX"}])
    state["header_map"] = {"100": {"subject": "Bob mail", "sender": "Bob <b@x>"}}
    with caplog.at_level("WARNING", logger="ai-inbox"):
        worker.run_once()
        worker.run_once()
    assert caplog.text.count("Automatic backfill will not claim") == 1
    assert fake_db.claimed == []


# --- Timezone selection -----------------------------------------------------

def test_timezone_explicit_env_wins(harness, monkeypatch, caplog):
    fake_db, _state = harness
    fake_db.preferences = {"ai_inbox_timezone": "Europe/Paris"}
    monkeypatch.setattr(Config, "TIMEZONE", "America/Chicago")
    with caplog.at_level("INFO", logger="ai-inbox"):
        assert worker._resolve_timezone(ALICE) == "America/Chicago"
    assert "TIMEZONE env var" in caplog.text


def test_timezone_ai_inbox_preference_used(harness, monkeypatch):
    fake_db, _state = harness
    fake_db.preferences = {"ai_inbox_timezone": "Europe/Paris", "timezone": "auto"}
    monkeypatch.setattr(Config, "TIMEZONE", "")
    assert worker._resolve_timezone(ALICE) == "Europe/Paris"


def test_timezone_invalid_ai_inbox_falls_through_to_timezone_pref(harness, monkeypatch):
    fake_db, _state = harness
    fake_db.preferences = {"ai_inbox_timezone": "Not/AZone", "timezone": "Asia/Tokyo"}
    monkeypatch.setattr(Config, "TIMEZONE", "")
    assert worker._resolve_timezone(ALICE) == "Asia/Tokyo"


def test_timezone_auto_and_missing_fall_back_to_utc(harness, monkeypatch):
    fake_db, _state = harness
    fake_db.preferences = {"timezone": "auto"}
    monkeypatch.setattr(Config, "TIMEZONE", "")
    assert worker._resolve_timezone(ALICE) == "UTC"
    fake_db.preferences = {}
    # Reset the change-log latch, then resolving again still yields UTC.
    worker._last_timezone_choice = None
    assert worker._resolve_timezone(ALICE) == "UTC"


def test_timezone_invalid_explicit_is_an_error(harness, monkeypatch):
    fake_db, _state = harness
    fake_db.preferences = {"ai_inbox_timezone": "Europe/Paris"}
    monkeypatch.setattr(Config, "TIMEZONE", "Not/AZone")
    with pytest.raises(ValueError, match="Unknown TIMEZONE"):
        worker._resolve_timezone(ALICE)


def test_timezone_logged_only_when_it_changes(harness, monkeypatch, caplog):
    fake_db, _state = harness
    monkeypatch.setattr(Config, "TIMEZONE", "")
    fake_db.preferences = {"ai_inbox_timezone": "Europe/Paris"}
    with caplog.at_level("INFO", logger="ai-inbox"):
        assert worker._resolve_timezone(ALICE) == "Europe/Paris"
        caplog.clear()
        assert worker._resolve_timezone(ALICE) == "Europe/Paris"
        assert "Using timezone" not in caplog.text
        fake_db.preferences = {"ai_inbox_timezone": "Asia/Tokyo"}
        assert worker._resolve_timezone(ALICE) == "Asia/Tokyo"
        assert "Asia/Tokyo" in caplog.text


def test_run_once_uses_chosen_timezone_everywhere(harness, monkeypatch):
    fake_db, state = harness
    fake_db.preferences = {"ai_inbox_timezone": "Europe/Paris"}
    monkeypatch.setattr(Config, "TIMEZONE", "")
    state["emails"] = [make_email(100)]
    state["llm_actions"] = []

    worker.run_once()

    assert state["tz_calls"] == ["Europe/Paris"]
    ((_items, _emails, _today, tz_sent),) = state["llm_calls"]
    assert tz_sent == "Europe/Paris"


def test_init_db_with_retry_recovers_from_transient_failure(monkeypatch):
    attempts = {"n": 0}

    def flaky_init():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("MariaDB not up yet")

    monkeypatch.setattr(worker.db, "init_db", flaky_init)
    worker._init_db_with_retry(max_attempts=5, initial_delay=0)
    assert attempts["n"] == 3


def test_init_db_with_retry_gives_up_after_max_attempts(monkeypatch):
    def always_fail():
        raise RuntimeError("still down")

    monkeypatch.setattr(worker.db, "init_db", always_fail)
    with pytest.raises(RuntimeError, match="still down"):
        worker._init_db_with_retry(max_attempts=2, initial_delay=0)


def test_build_id_full_sha_truncated_to_12(monkeypatch):
    monkeypatch.setattr(Config, "BUILD_COMMIT", "0123456789abcdef0123456789abcdef01234567")
    assert worker._build_id() == "0123456789ab"


def test_build_id_short_hash_and_version_strings_kept(monkeypatch):
    monkeypatch.setattr(Config, "BUILD_COMMIT", "abc1234")
    assert worker._build_id() == "abc1234"
    monkeypatch.setattr(Config, "BUILD_COMMIT", "v1.2.3")
    assert worker._build_id() == "v1.2.3"
    monkeypatch.setattr(Config, "BUILD_COMMIT", "  padded  ")
    assert worker._build_id() == "padded"


def test_build_id_git_fallback_then_unknown(monkeypatch):
    monkeypatch.setattr(Config, "BUILD_COMMIT", "")

    class Result:
        returncode = 0
        stdout = "deadbee\n"

    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **k: Result())
    assert worker._build_id() == "deadbee"

    class Failed:
        returncode = 128
        stdout = ""

    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **k: Failed())
    assert worker._build_id() == "unknown"

    def boom(*a, **k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(worker.subprocess, "run", boom)
    assert worker._build_id() == "unknown"


# --- Retention pruning ------------------------------------------------------

def test_prune_runs_once_per_day_with_configured_days(harness, monkeypatch):
    fake_db, state = harness
    monkeypatch.setattr(Config, "RUNS_RETENTION_DAYS", 30)
    monkeypatch.setattr(Config, "ITEMS_RETENTION_DAYS", 0)
    monkeypatch.setattr(Config, "EMAILS_RETENTION_DAYS", 365)
    state["emails"] = [make_email(100)]
    state["llm_actions"] = []

    worker.run_once()
    worker.run_once()

    assert len(fake_db.prune_calls) == 1
    call = fake_db.prune_calls[0]
    assert call["user_id"] == ALICE
    assert (call["runs_days"], call["items_days"], call["emails_days"]) == (30, 0, 365)
    assert call["today"] == TODAY

    # Next day (stale latch): prune runs again.
    worker._last_prune_date = date(2026, 1, 14)
    worker.run_once()
    assert len(fake_db.prune_calls) == 2


def test_prune_skipped_when_all_retention_disabled(harness, monkeypatch):
    fake_db, _state = harness
    monkeypatch.setattr(Config, "RUNS_RETENTION_DAYS", 0)
    monkeypatch.setattr(Config, "ITEMS_RETENTION_DAYS", 0)
    monkeypatch.setattr(Config, "EMAILS_RETENTION_DAYS", 0)
    worker.run_once()
    assert fake_db.prune_calls == []


def test_prune_failure_does_not_fail_run(harness, monkeypatch):
    fake_db, state = harness
    fake_db.prune_error = RuntimeError("delete failed")
    state["emails"] = [make_email(100)]
    state["llm_actions"] = []

    worker.run_once()

    assert state["llm_calls"]  # mail still processed
    run = list(fake_db.runs.values())[0]
    assert run["error"] is None
