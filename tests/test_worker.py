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

    # --- user resolution ---
    def resolve_roundcube_user_id(self):
        self.events.append("resolve")
        if self.resolve_error:
            raise self.resolve_error
        return self.resolve_result

    def claim_null_user_rows(self, user_id):
        self.events.append("claim")
        self.claimed.append(user_id)
        return {}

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
             "llm_calls": [], "fetch_calls": []}

    monkeypatch.setattr(worker.db, "resolve_roundcube_user_id", fake_db.resolve_roundcube_user_id)
    monkeypatch.setattr(worker.db, "claim_null_user_rows", fake_db.claim_null_user_rows)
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

    def fake_llm(current_items, new_emails, today=None):
        state["llm_calls"].append((current_items, new_emails, today))
        fake_db.events.append("llm")
        if state["llm_error"]:
            raise state["llm_error"]
        return state["llm_actions"]

    monkeypatch.setattr(worker.imap_client, "fetch_new_emails", fake_fetch)
    monkeypatch.setattr(worker.imap_client, "get_lookback_date",
                        lambda: datetime(2026, 1, 8, tzinfo=timezone.utc))
    monkeypatch.setattr(worker.llm_client, "call_llm", fake_llm)
    monkeypatch.setattr(worker, "today_in_timezone", lambda tz=None: TODAY)
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", False)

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

    ((items_sent, _emails_sent, today_sent),) = state["llm_calls"]
    assert [i["id"] for i in items_sent] == [11]  # not user 99's item 22
    assert today_sent == TODAY

    apply_event = [e for e in fake_db.events
                   if isinstance(e, tuple) and e[0] == "apply_and_record"][0]
    _name, _actions, _uids, valid_item_ids, batch_uids, today_arg = apply_event
    assert valid_item_ids == {11}
    assert batch_uids == {"100"}
    assert today_arg == TODAY


def test_backfill_off_by_default(harness, monkeypatch):
    fake_db, _state = harness
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", False)
    worker.run_once()
    assert fake_db.claimed == []


def test_backfill_on_when_opted_in(harness, monkeypatch):
    fake_db, _state = harness
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", True)
    worker.run_once()
    assert fake_db.claimed == [ALICE]
    # Claim happens before recalc so claimed items are in scope this cycle.
    names = _event_names(fake_db)
    assert names.index("claim") < names.index("recalc")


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
