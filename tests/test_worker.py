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


def make_email(uid, folder=None, message_id=None, subject=None, sender=None):
    email = {
        "uid": str(uid),
        "subject": subject if subject is not None else f"Subject {uid}",
        "sender": sender if sender is not None else "Sender <s@example.com>",
        "date": datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc),
        "body": f"Body {uid}",
    }
    if folder is not None:
        email["folder"] = folder
    if message_id is not None:
        email["message_id"] = message_id
    return email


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
        # Multi-folder / decisions state
        self.message_id_map = {}   # message_id -> processed email row dict
        self.examples = []         # get_decided_email_examples result
        self.applied_emails = []   # copies of emails passed to apply, per call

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
        return {uid for (u, f, uid) in self.processed
                if u == user_id and f == folder}

    def get_email_by_message_id(self, user_id, message_id):
        self.events.append(("get_by_message_id", user_id, message_id))
        row = self.message_id_map.get(message_id)
        return dict(row) if row else None

    def get_decided_email_examples(self, user_id):
        self.events.append(("get_examples", user_id))
        return [dict(e) for e in self.examples]

    def get_active_items(self, user_id):
        self.events.append(("get_active_items", user_id))
        return [dict(i) for i in self.items
                if i["user_id"] == user_id]

    def apply_actions_and_record_emails(self, actions, emails, user_id, folder,
                                        valid_item_ids=None, batch_uids=None, today=None):
        self.events.append(("apply_and_record", actions, [e["uid"] for e in emails],
                            valid_item_ids, batch_uids, today))
        if self.apply_error:
            raise self.apply_error
        self.applied_emails.append([dict(e) for e in emails])
        for e in emails:
            self.processed.add((user_id, e.get("folder") or folder, str(e["uid"])))
        return {"added": 1, "updated": 0, "cancelled": 0, "completed": 0}

    def recorded_emails(self):
        """All email dicts passed to apply across calls this test ran."""
        return [e for batch in self.applied_emails for e in batch]


@pytest.fixture()
def harness(monkeypatch):
    fake_db = FakeDB()
    state = {"emails": [], "fetch_error": None, "fetch_errors": {},
             "llm_actions": [], "llm_error": None, "llm_too_long": set(),
             "triage_calls": [], "reconcile_calls": [], "triage_map": {},
             "triage_fail_uids": set(),
             "fetch_calls": [], "tz_calls": [],
             "header_map": {}, "header_error": None, "header_errors": {},
             "header_calls": []}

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
    monkeypatch.setattr(worker.db, "get_email_by_message_id",
                        fake_db.get_email_by_message_id)
    monkeypatch.setattr(worker.db, "get_decided_email_examples",
                        fake_db.get_decided_email_examples)
    monkeypatch.setattr(worker.db, "apply_actions_and_record_emails",
                        fake_db.apply_actions_and_record_emails)

    def fake_fetch(since, exclude_uids=None, folder=None, limit=None):
        requested = folder or Config.IMAP_FOLDER
        state["fetch_calls"].append({"since": since, "exclude": exclude_uids,
                                     "folder": requested, "limit": limit})
        fake_db.events.append("fetch")
        error = state["fetch_errors"].get(requested) or state["fetch_error"]
        if error:
            raise error
        # Respect the folder and the exclusion like the real
        # fetch_new_emails does; emails without a folder belong to
        # whichever folder is being fetched (single-folder tests).
        exclude = {str(u) for u in (exclude_uids or set())}
        fetched = [
            e for e in state["emails"]
            if (e.get("folder") or requested) == requested
            and str(e["uid"]) not in exclude
        ]
        return fetched if limit is None else fetched[:limit]

    def fake_triage(emails, *, settings=None, examples=None, active_titles=None,
                    today=None, timezone_name=None, batch_size=None, body_chars=None):
        state["triage_calls"].append({
            "emails": list(emails), "settings": settings, "examples": examples,
            "active_titles": active_titles, "today": today,
            "timezone_name": timezone_name,
        })
        fake_db.events.append("triage")
        if state["llm_error"]:
            raise state["llm_error"]
        if state["triage_fail_uids"] & {str(e["uid"]) for e in emails}:
            raise RuntimeError("triage boom")
        # Default: track everything (the pre-decisions behaviour); tests
        # override per (folder, uid) via state["triage_map"]. A map value
        # of None means "the LLM gave no decision for this email".
        decisions = {}
        for email in emails:
            key = (email.get("folder") or Config.IMAP_FOLDER, str(email["uid"]))
            verdict = state["triage_map"].get(key, {
                "decision": "track", "priority": "normal",
                "reason": f"Tracked {key[1]}",
            })
            if verdict is not None:
                decisions[key] = verdict
        return decisions

    def fake_reconcile(tracked_emails, current_items, today=None, timezone_name=None):
        state["reconcile_calls"].append(
            (list(tracked_emails), current_items, today, timezone_name))
        fake_db.events.append("reconcile")
        if state["llm_error"]:
            raise state["llm_error"]
        return state["llm_actions"], set(state["llm_too_long"])

    def fake_fetch_headers(uids, batch_size=100, folder=None):
        state["header_calls"].append((list(uids), batch_size, folder))
        fake_db.events.append("fetch_headers")
        error = state["header_errors"].get(folder) or state["header_error"]
        if error:
            raise error
        result = {}
        for uid in uids:
            for key in ((folder, str(uid)), str(uid)):
                if key in state["header_map"]:
                    result[str(uid)] = state["header_map"][key]
                    break
        return result

    def fake_today(tz=None):
        state["tz_calls"].append(tz)
        return TODAY

    monkeypatch.setattr(worker.imap_client, "fetch_new_emails", fake_fetch)
    monkeypatch.setattr(worker.imap_client, "fetch_email_headers", fake_fetch_headers)
    monkeypatch.setattr(worker.imap_client, "get_lookback_date",
                        lambda tz_name=None: datetime(2026, 1, 8, tzinfo=timezone.utc))
    monkeypatch.setattr(worker.llm_client, "triage_emails", fake_triage)
    monkeypatch.setattr(worker.llm_client, "reconcile_actions", fake_reconcile)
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
    assert state["triage_calls"] == [] and state["reconcile_calls"] == []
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

    ((_tracked_sent, items_sent, today_sent, tz_sent),) = state["reconcile_calls"]
    assert [i["id"] for i in items_sent] == [11]  # not user 99's item 22
    assert today_sent == TODAY
    assert tz_sent == "UTC"  # no explicit env, no preferences -> UTC

    apply_event = [e for e in fake_db.events
                   if isinstance(e, tuple) and e[0] == "apply_and_record"][0]
    _name, _actions, _uids, valid_item_ids, batch_uids, today_arg = apply_event
    assert valid_item_ids == {11}
    assert batch_uids == {(Config.IMAP_FOLDER, "100")}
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
    # claimed UID excluded via processed
    assert state["triage_calls"] == [] and state["reconcile_calls"] == []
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
    # Only comparable rows are fetched (the both-empty row is not), for
    # their own folder.
    assert state["header_calls"] == [(["100", "999"], 100, "INBOX")]
    # Claimed 100 is not processed again; only new 102 reaches triage.
    assert [e["uid"] for call in state["triage_calls"] for e in call["emails"]] == ["102"]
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


def test_auto_multiple_folders_each_verified_against_their_own_folder(harness):
    """NULL rows in several folders: each folder is checked against
    this mailbox's headers *for that folder*; claiming needs matches
    and no mismatches overall."""
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"},
        {"id": 2, "uid": "200", "subject": "Archived 200",
         "sender": "Sender <s@example.com>", "folder": "Archive"},
    ])
    state["header_map"] = {
        ("INBOX", "100"): {"subject": "Subject 100",
                           "sender": "Sender <s@example.com>"},
        ("Archive", "200"): {"subject": "Archived 200",
                             "sender": "Sender <s@example.com>"},
    }
    worker.run_once()
    assert fake_db.claimed == [ALICE]
    assert state["header_calls"] == [(["200"], 100, "Archive"),
                                     (["100"], 100, "INBOX")]


def test_auto_unverifiable_other_folder_blocks_claim_but_not_processing(harness):
    """A non-default folder whose check fails (e.g. deleted from the
    mailbox) blocks claiming, but the cycle still processes mail --
    unlike the default folder, whose check failure fails the run."""
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"},
        {"id": 2, "uid": "200", "subject": "Archived 200",
         "sender": "Sender <s@example.com>", "folder": "Archive"},
    ])
    state["header_map"] = {
        ("INBOX", "100"): {"subject": "Subject 100",
                           "sender": "Sender <s@example.com>"},
    }
    state["header_errors"] = {"Archive": RuntimeError("folder gone")}
    state["emails"] = [make_email(300)]

    worker.run_once()

    assert fake_db.claimed == []
    # Processing continued: the fresh email was fetched and triaged...
    assert [e["uid"] for call in state["triage_calls"] for e in call["emails"]] == ["300"]
    # ...and the run itself did not fail.
    run = list(fake_db.runs.values())[0]
    assert run["error"] is None


def test_auto_mismatch_in_other_folder_blocks_claim(harness):
    fake_db, state = harness
    fake_db.users_count = 2
    _seed_null_emails(fake_db, [
        {"id": 1, "uid": "100", "subject": "Subject 100",
         "sender": "Sender <s@example.com>", "folder": "INBOX"},
        {"id": 2, "uid": "200", "subject": "Archived 200",
         "sender": "Sender <s@example.com>", "folder": "Archive"},
    ])
    state["header_map"] = {
        ("INBOX", "100"): {"subject": "Subject 100",
                           "sender": "Sender <s@example.com>"},
        ("Archive", "200"): {"subject": "Someone else's mail",
                             "sender": "Other <o@x>"},
    }
    worker.run_once()
    assert fake_db.claimed == []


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
    assert state["triage_calls"] == [] and state["reconcile_calls"] == []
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
    (triage_call,) = state["triage_calls"]
    assert triage_call["timezone_name"] == "Europe/Paris"
    assert triage_call["today"] == TODAY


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

    assert state["triage_calls"]  # mail still processed
    run = list(fake_db.runs.values())[0]
    assert run["error"] is None


# --- Multi-folder watching, settings, decisions -----------------------------

def _set_settings(fake_db, **settings):
    fake_db.preferences = {"ai_inbox_settings": settings}


def _recorded_by_key(fake_db):
    return {
        (e.get("folder") or Config.IMAP_FOLDER, str(e["uid"])): e
        for e in fake_db.recorded_emails()
    }


def _applied_actions(fake_db):
    event = [e for e in fake_db.events
             if isinstance(e, tuple) and e[0] == "apply_and_record"][0]
    return event[1]


def test_two_folders_same_uid_are_decided_independently(harness):
    fake_db, state = harness
    _set_settings(fake_db, folders=["INBOX", "Alert"])
    state["emails"] = [
        make_email(5, folder="INBOX", subject="Dentist moved"),
        make_email(5, folder="Alert", subject="Nightly backup ok"),
    ]
    state["triage_map"] = {
        ("INBOX", "5"): {"decision": "track", "priority": "normal",
                         "reason": "Appointment moved"},
        ("Alert", "5"): {"decision": "skip", "priority": "low",
                         "reason": "Routine backup report"},
    }
    state["llm_actions"] = [
        {"op": "add", "title": "Dentist", "source_folder": "INBOX",
         "source_uid": "5", "priority": "normal"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[("INBOX", "5")]["decision"] == "track"
    assert recorded[("Alert", "5")]["decision"] == "skip"
    assert fake_db.processed == {
        (ALICE, "INBOX", "5"), (ALICE, "Alert", "5")}
    (_n, _a, _u, _v, batch_uids, _t) = [
        e for e in fake_db.events
        if isinstance(e, tuple) and e[0] == "apply_and_record"][0]
    assert batch_uids == {("INBOX", "5"), ("Alert", "5")}


def test_failing_folder_does_not_block_others_and_is_recorded_on_run(harness):
    fake_db, state = harness
    _set_settings(fake_db, folders=["INBOX", "Gone"])
    state["emails"] = [make_email(7, folder="INBOX")]
    state["fetch_errors"] = {"Gone": RuntimeError("folder does not exist")}
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "source_folder": "INBOX",
         "source_uid": "7"}]

    worker.run_once()

    # The healthy folder was still processed and saved...
    assert fake_db.processed == {(ALICE, "INBOX", "7")}
    # ...and the failure is recorded on the run.
    run = list(fake_db.runs.values())[0]
    assert "Gone" in run["error"]
    assert "folder does not exist" in run["error"]
    assert run["emails_processed"] == 1


def test_newly_added_folder_starts_from_lookback_baseline(harness):
    fake_db, state = harness
    _set_settings(fake_db, folders=["INBOX", "NewFolder"])
    fake_db.processed = {(ALICE, "INBOX", "100")}  # INBOX long established
    state["emails"] = [make_email(7, folder="NewFolder")]
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "source_folder": "NewFolder",
         "source_uid": "7"}]

    worker.run_once()

    by_folder = {c["folder"]: c for c in state["fetch_calls"]}
    # Established folder: watermark exclusion. Brand-new folder: no
    # processed mail yet, so fetch_new_emails applies the LOOKBACK_DAYS
    # baseline instead of a watermark.
    assert by_folder["INBOX"]["exclude"] == {"100"}
    assert by_folder["NewFolder"]["exclude"] == set()
    assert (ALICE, "NewFolder", "7") in fake_db.processed


def test_busy_folder_cannot_starve_other_folders(harness, monkeypatch):
    fake_db, state = harness
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 4)
    _set_settings(fake_db, folders=["INBOX", "Alert"])
    state["emails"] = (
        [make_email(i, folder="INBOX") for i in range(1, 11)]
        + [make_email(1, folder="Alert")]
    )
    state["llm_actions"] = []

    worker.run_once()

    limits = {c["folder"]: c["limit"] for c in state["fetch_calls"]}
    assert limits == {"INBOX": 2, "Alert": 2}  # fair halves of 4
    assert (ALICE, "Alert", "1") in fake_db.processed  # not starved
    assert len([p for p in fake_db.processed if p[1] == "INBOX"]) == 2


def test_fair_share_splits_budget_with_ceiling():
    assert worker._fair_share(50, 2) == 25
    assert worker._fair_share(50, 3) == 17
    assert worker._fair_share(2, 3) == 1   # everyone gets at least one
    assert worker._fair_share(0, 3) == 0
    assert worker._fair_share(10, 0) == 0


def test_moved_copies_are_duplicate_with_null_user_decision(harness):
    """Copies are always stored decision='duplicate', user_decision=NULL
    -- whatever the original's decision was -- so the plugin never lists
    the same email twice. Reason/priority still copy across."""
    fake_db, state = harness
    _set_settings(fake_db, folders=["INBOX", "Alert"])
    # Originals already processed (in INBOX); the same messages now
    # appear in Alert with new UIDs but identical Message-ID,
    # sender and subject.
    fake_db.message_id_map = {
        "<m1@x>": {"folder": "INBOX", "uid": "5", "decision": "track",
                   "reason": "Critical alert firing", "priority": "high",
                   "user_decision": None,
                   "subject": "Orig 1", "sender": "Orig <o@x>"},
        "<m2@x>": {"folder": "INBOX", "uid": "6", "decision": "skip",
                   "reason": "Routine report", "priority": "low",
                   "user_decision": None,
                   "subject": "Orig 2", "sender": "Orig <o@x>"},
        "<m3@x>": {"folder": "INBOX", "uid": "7", "decision": "review",
                   "reason": "Unclear invoice", "priority": "normal",
                   "user_decision": None,
                   "subject": "Orig 3", "sender": "Orig <o@x>"},
        "<m4@x>": {"folder": "INBOX", "uid": "8", "decision": "review",
                   "reason": "Unclear invoice", "priority": "normal",
                   "user_decision": "skip",
                   "subject": "Orig 4", "sender": "Orig <o@x>"},
    }
    state["emails"] = [
        make_email(91, folder="Alert", message_id="<m1@x>",
                   subject="Orig 1", sender="Orig <o@x>"),
        make_email(92, folder="Alert", message_id="<m2@x>",
                   subject="Orig 2", sender="Orig <o@x>"),
        make_email(93, folder="Alert", message_id="<m3@x>",
                   subject="Orig 3", sender="Orig <o@x>"),
        make_email(94, folder="Alert", message_id="<m4@x>",
                   subject="Orig 4", sender="Orig <o@x>"),
    ]

    worker.run_once()

    # No LLM call at all for moved copies.
    assert state["triage_calls"] == []
    assert state["reconcile_calls"] == []
    recorded = _recorded_by_key(fake_db)
    for uid in ("91", "92", "93", "94"):
        copy = recorded[("Alert", uid)]
        assert copy["decision"] == "duplicate"
        assert copy["user_decision"] is None
    # Reason/priority still copy from the original for context.
    assert recorded[("Alert", "91")]["reason"] == "Critical alert firing"
    assert recorded[("Alert", "91")]["priority"] == "high"
    assert (ALICE, "Alert", "91") in fake_db.processed


def test_reused_message_id_with_different_subject_is_not_a_copy(harness):
    """Same Message-ID but a different subject: a reused ID must not
    hide a different email -- it goes through triage normally."""
    fake_db, state = harness
    _set_settings(fake_db, folders=["INBOX", "Alert"])
    fake_db.message_id_map = {
        "<m1@x>": {"folder": "INBOX", "uid": "5", "decision": "track",
                   "reason": "r", "priority": "high", "user_decision": None,
                   "subject": "Real subject", "sender": "A <a@x>"},
    }
    state["emails"] = [
        make_email(9, folder="Alert", message_id="<m1@x>",
                   subject="Different", sender="A <a@x>"),
    ]
    state["triage_map"] = {
        ("Alert", "9"): {"decision": "track", "priority": "normal",
                         "reason": "A different email entirely"},
    }
    state["llm_actions"] = [
        {"op": "add", "title": "Different", "source_folder": "Alert",
         "source_uid": "9"}]

    worker.run_once()

    assert len(state["triage_calls"]) == 1  # triaged, not treated as copy
    recorded = _recorded_by_key(fake_db)[("Alert", "9")]
    assert recorded["decision"] == "track"


def test_same_email_in_two_folders_same_run_one_is_duplicate(harness):
    """The same message sitting in two watched folders: the first (in
    processing order) is triaged normally, the other is a duplicate."""
    fake_db, state = harness
    _set_settings(fake_db, folders=["INBOX", "Alert"])
    primary = make_email(50, folder="INBOX", message_id="<same@x>",
                         subject="Same", sender="S <s@x>")
    primary["date"] = datetime(2026, 1, 14, 9, 0, tzinfo=timezone.utc)
    twin = make_email(51, folder="Alert", message_id="<same@x>",
                      subject="Same", sender="S <s@x>")
    state["emails"] = [primary, twin]
    state["triage_map"] = {
        ("INBOX", "50"): {"decision": "track", "priority": "normal",
                          "reason": "Task"},
    }
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "source_folder": "INBOX",
         "source_uid": "50"}]

    worker.run_once()

    (call,) = state["triage_calls"]
    assert [e["uid"] for e in call["emails"]] == ["50"]  # only the primary
    recorded = _recorded_by_key(fake_db)
    assert recorded[("INBOX", "50")]["decision"] == "track"
    assert recorded[("Alert", "51")]["decision"] == "duplicate"
    assert recorded[("Alert", "51")]["user_decision"] is None


def _set_plugin_examples(fake_db, entries):
    fake_db.preferences = {**fake_db.preferences,
                           "ai_inbox_examples": entries}


def test_plugin_examples_merged_into_triage_prompt(harness):
    """Saved plugin decisions appear in the prompt examples ahead of
    older decided rows, the total capped at 30 and balanced between
    track and skip."""
    fake_db, state = harness
    _set_plugin_examples(fake_db, [
        {"decision": "track", "sender": "Boss <b@x>",
         "subject": "Plan offsite", "message_id": "<p1@x>",
         "uid": "900", "folder": "INBOX"},
        {"decision": "skip", "sender": "News <n@x>",
         "subject": "Daily digest", "message_id": "",
         "uid": "901", "folder": "INBOX"},
    ])
    fake_db.examples = (
        [{"sender": f"T{i} <t@x>", "subject": f"Old track {i}",
          "decision": "track"} for i in range(20)]
        + [{"sender": f"S{i} <s@x>", "subject": f"Old skip {i}",
            "decision": "skip"} for i in range(20)])
    state["emails"] = [make_email(100)]

    worker.run_once()

    (call,) = state["triage_calls"]
    examples = call["examples"]
    assert len(examples) == 30
    assert [e["decision"] for e in examples].count("track") == 15
    assert [e["decision"] for e in examples].count("skip") == 15
    tracks = [e for e in examples if e["decision"] == "track"]
    skips = [e for e in examples if e["decision"] == "skip"]
    assert tracks[0]["subject"] == "Plan offsite"   # not crowded out
    assert skips[0]["subject"] == "Daily digest"
    assert all(set(e) == {"sender", "subject", "decision"} for e in examples)


def test_plugin_skip_decision_skips_llm_by_uid_and_folder(harness):
    """No Message-ID in the entry: match on uid + folder, record the
    user's skip (with user_decision), and never call the LLM."""
    fake_db, state = harness
    _set_plugin_examples(fake_db, [
        {"decision": "skip", "sender": "Ads <a@x>", "subject": "Sale!",
         "message_id": "", "uid": "100", "folder": "INBOX"}])
    state["emails"] = [make_email(100, sender="Ads <a@x>", subject="Sale!")]

    worker.run_once()

    assert state["triage_calls"] == [] and state["reconcile_calls"] == []
    assert _applied_actions(fake_db) == []
    recorded = _recorded_by_key(fake_db)
    assert recorded[("INBOX", "100")]["decision"] == "skip"
    assert recorded[("INBOX", "100")]["user_decision"] == "skip"


def test_plugin_track_decision_adds_no_second_item(harness):
    """The plugin already created the item when the user tracked the
    email, so the worker records the decision but sends no add (and
    never asks the LLM). Header matching tolerates case/whitespace
    differences between the saved entry and the fetched email."""
    fake_db, state = harness
    _set_plugin_examples(fake_db, [
        {"decision": "track", "sender": "Boss <b@x>",
         "subject": "Plan offsite", "message_id": "<p1@x>",
         "uid": "55", "folder": "INBOX"}])
    state["emails"] = [make_email(100, message_id="<p1@x>",
                                  sender="boss <b@x>",
                                  subject="Plan  offsite")]

    worker.run_once()

    assert state["triage_calls"] == [] and state["reconcile_calls"] == []
    assert _applied_actions(fake_db) == []
    recorded = _recorded_by_key(fake_db)
    assert recorded[("INBOX", "100")]["decision"] == "track"
    assert recorded[("INBOX", "100")]["user_decision"] == "track"


def test_plugin_entry_matches_email_moved_to_another_folder(harness):
    """An entry saved for INBOX uid 5 matches the same message now in
    Alert uid 77 via Message-ID + subject + sender address."""
    fake_db, state = harness
    _set_settings(fake_db, folders=["INBOX", "Alert"])
    _set_plugin_examples(fake_db, [
        {"decision": "skip", "sender": "Ops <o@x>", "subject": "Deploy done",
         "message_id": "<moved@x>", "uid": "5", "folder": "INBOX"}])
    state["emails"] = [make_email(77, folder="Alert",
                                  message_id="<moved@x>",
                                  sender="Ops <o@x>", subject="Deploy done")]

    worker.run_once()

    assert state["triage_calls"] == []
    recorded = _recorded_by_key(fake_db)
    assert recorded[("Alert", "77")]["decision"] == "skip"
    assert recorded[("Alert", "77")]["user_decision"] == "skip"


def _worker_sender(from_header):
    """The sender string the worker's real IMAP parser
    (``imap_client._parse_email``) produces for a raw From header."""
    raw = (f"From: {from_header}\r\nSubject: Hello\r\n"
           f"Message-ID: <moved@x>\r\n\r\nbody\r\n").encode()
    parsed = worker.imap_client._parse_email({"77": {"RFC822": raw}}, "77")
    return parsed["sender"]


def _moved_email(sender):
    return make_email(77, folder="Alert", message_id="<moved@x>",
                      subject="Hello", sender=sender)


def _plugin_entry(**overrides):
    entry = {"decision": "skip", "sender": "Ops <o@x>", "subject": "Hello",
             "message_id": "<moved@x>", "uid": "5", "folder": "INBOX"}
    entry.update(overrides)
    return worker._parse_plugin_examples([entry])[0]


def test_plugin_match_survives_from_formatting_differences():
    """The plugin and the worker format the same From header
    differently (quotes dropped/added, RFC 2047 decoded), so a
    Message-ID entry matches after a folder move on the sender
    *address*, not the full header text."""
    cases = [
        # (raw header, plugin's stored text)
        ('"Grafana Alerts" <alerts@example.com>',
         '"Grafana Alerts" <alerts@example.com>'),
        ("A.B. Shop <s@x.de>", "A.B. Shop <s@x.de>"),
        ("=?UTF-8?Q?Acme=2C_Inc?= <a@x.de>", "Acme, Inc <a@x.de>"),
    ]
    for raw_from, plugin_sender in cases:
        worker_sender = _worker_sender(raw_from)
        assert worker_sender != plugin_sender  # formatting really differs
        entry = _plugin_entry(sender=plugin_sender)
        # The entry is for INBOX uid 5; the email has moved to
        # Alert uid 77, so only the address path can match.
        assert worker._plugin_entry_matches(
            entry, _moved_email(worker_sender)), plugin_sender


def test_plugin_match_bob_comment_sender_needs_same_uid_and_folder():
    """The worker's parser reduces "Bob [Acme] <b@x.de>" to just
    "Bob" -- no address at all -- so that entry can only match via
    the same uid + folder; two missing addresses never match."""
    worker_sender = _worker_sender("Bob [Acme] <b@x.de>")
    assert worker_sender == "Bob"
    same_place = _plugin_entry(sender="Bob [Acme] <b@x.de>",
                               uid="77", folder="Alert")
    assert worker._plugin_entry_matches(
        same_place, _moved_email(worker_sender))
    moved = _plugin_entry(sender="Bob [Acme] <b@x.de>")
    assert not worker._plugin_entry_matches(
        moved, _moved_email(worker_sender))


def test_plugin_different_address_same_message_id_does_not_match():
    """Same Message-ID and subject after a move, but a different
    sender address: not the email the user decided on."""
    entry = _plugin_entry(sender="Alice <alice@x.de>")
    email = _moved_email(_worker_sender("Mallory <mallory@x.de>"))
    assert not worker._plugin_entry_matches(entry, email)


def test_plugin_entry_with_wrong_subject_falls_through_to_llm(harness):
    """Message-ID alone is not enough: a different subject means a
    different email (or a reused ID), so the LLM decides as usual."""
    fake_db, state = harness
    _set_plugin_examples(fake_db, [
        {"decision": "skip", "sender": "Ops <o@x>", "subject": "Deploy done",
         "message_id": "<moved@x>", "uid": "5", "folder": "INBOX"}])
    state["emails"] = [make_email(77, message_id="<moved@x>",
                                  sender="Ops <o@x>", subject="Deploy done!")]
    state["triage_map"] = {("INBOX", "77"): {"decision": "skip",
                                             "priority": "low",
                                             "reason": "FYI"}}

    worker.run_once()

    (call,) = state["triage_calls"]
    assert [e["uid"] for e in call["emails"]] == ["77"]
    recorded = _recorded_by_key(fake_db)
    assert recorded[("INBOX", "77")].get("user_decision") is None


def test_malformed_plugin_examples_are_ignored(harness):
    """Missing/malformed ai_inbox_examples never fail the run; only
    well-formed entries are used (as prompt examples and matches)."""
    fake_db, state = harness
    _set_plugin_examples(fake_db, [
        "junk",
        {"decision": "maybe", "sender": "A <a@x>", "subject": "Hi"},
        {"decision": "skip"},                                   # no headers
        {"decision": "track", "sender": 42, "subject": "Hi"},   # wrong types
        {"decision": "skip", "sender": "A <a@x>", "subject": "Hi",
         "message_id": None, "uid": "999", "folder": "INBOX"},  # valid, no match
    ])
    state["emails"] = [make_email(100)]
    state["triage_map"] = {("INBOX", "100"): {"decision": "skip",
                                             "priority": "low",
                                             "reason": "FYI"}}

    worker.run_once()

    (call,) = state["triage_calls"]
    assert call["examples"] == [
        {"sender": "A <a@x>", "subject": "Hi", "decision": "skip"}]
    recorded = _recorded_by_key(fake_db)
    assert recorded[("INBOX", "100")]["decision"] == "skip"
    assert recorded[("INBOX", "100")].get("user_decision") is None


def test_parse_plugin_examples_tolerates_anything():
    assert worker._parse_plugin_examples(None) == []
    assert worker._parse_plugin_examples("nope") == []
    assert worker._parse_plugin_examples({"decision": "skip"}) == []
    assert worker._parse_plugin_examples([1, None, "x"]) == []
    entries = worker._parse_plugin_examples([
        {"decision": " Track ", "sender": "B <b@x>", "subject": "S",
         "message_id": "plain@x", "uid": 12, "folder": "INBOX"}])
    assert entries == [{"decision": "track", "sender": "B <b@x>",
                        "subject": "S", "message_id": "plain@x",
                        "uid": "12", "folder": "INBOX"}]
    # A PHP serialized list parses back as an int-keyed dict.
    as_php = worker._parse_plugin_examples(
        {1: {"decision": "skip", "sender": "A <a@x>", "subject": "Two"},
         0: {"decision": "track", "sender": "B <b@x>", "subject": "One"}})
    assert [e["subject"] for e in as_php] == ["One", "Two"]


def test_missing_llm_decision_is_still_recorded_as_review(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100), make_email(101)]
    # The LLM never decides uid 101 (both asks): the harness returns no
    # verdict for it. It must still be recorded (as review), not stranded
    # below the UID watermark.
    state["triage_map"] = {
        (Config.IMAP_FOLDER, "101"): None,
        (Config.IMAP_FOLDER, "100"): {"decision": "track",
                                      "priority": "normal", "reason": "Task"},
    }
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "source_uid": "100"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "101")]["decision"] == "review"
    assert recorded[(Config.IMAP_FOLDER, "101")]["reason"] == \
        "The LLM gave no decision"
    assert fake_db.processed == {
        (ALICE, Config.IMAP_FOLDER, "100"), (ALICE, Config.IMAP_FOLDER, "101")}


@pytest.mark.parametrize("unsure,expected_decision,expected_priority", [
    ("track", "track", "low"),
    ("skip", "skip", "normal"),
    ("review", "review", "normal"),
])
def test_unsure_setting_applied_in_code(harness, unsure,
                                        expected_decision, expected_priority):
    fake_db, state = harness
    _set_settings(fake_db, unsure=unsure)
    state["emails"] = [make_email(100)]
    state["triage_map"] = {
        (Config.IMAP_FOLDER, "100"): {"decision": "review",
                                      "priority": "normal",
                                      "reason": "Might be actionable"},
    }
    state["llm_actions"] = [
        {"op": "add", "title": "Maybe", "source_uid": "100"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == expected_decision
    assert recorded["priority"] == expected_priority
    if expected_decision == "track":
        assert state["reconcile_calls"]  # tracked email goes to reconcile
    else:
        assert state["reconcile_calls"] == []


def test_always_rule_wins_over_never_and_supports_pipe(harness):
    fake_db, state = harness
    _set_settings(fake_db,
                  always=["boss@x | invoice"],
                  never=["boss@x"])
    state["emails"] = [
        # Matches always (sender AND subject) and never -> always wins.
        make_email(1, sender="Boss <boss@x>", subject="Invoice #7"),
        # Matches never only.
        make_email(2, sender="Boss <boss@x>", subject="Lunch Friday?"),
    ]
    state["llm_actions"] = [
        {"op": "add", "title": "Pay invoice", "source_uid": "1"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    invoice = recorded[(Config.IMAP_FOLDER, "1")]
    assert invoice["decision"] == "track"
    assert invoice["reason"] == "Matched your rule: boss@x | invoice"
    lunch = recorded[(Config.IMAP_FOLDER, "2")]
    assert lunch["decision"] == "skip"
    assert lunch["reason"] == "Matched your rule: boss@x"
    # The never-rule email never reaches the LLM. The always-rule email
    # does (for its priority only) -- and nothing else.
    (call,) = state["triage_calls"]
    assert [e["uid"] for e in call["emails"]] == ["1"]


def test_always_rule_llm_priority_used_but_cannot_skip(harness):
    fake_db, state = harness
    _set_settings(fake_db, always=["alerts@x"])
    state["emails"] = [
        make_email(1, sender="Alerts <alerts@x>", subject="Disk almost full")]
    # The LLM would skip it (but at high priority) -- the rule forces track
    # and only the priority is taken from the LLM.
    state["triage_map"] = {
        (Config.IMAP_FOLDER, "1"): {"decision": "skip", "priority": "high",
                                    "reason": "Just a warning"},
    }
    # Reconcile ignores the forced-track email entirely...
    state["llm_actions"] = []

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "1")]
    assert recorded["decision"] == "track"
    assert recorded["priority"] == "high"
    assert recorded["reason"] == "Matched your rule: alerts@x"
    # ...so the worker synthesizes an add with the subject as title.
    (action,) = _applied_actions(fake_db)
    assert action["op"] == "add"
    assert action["title"] == "Disk almost full"
    assert action["priority"] == "high"
    assert action["source_uid"] == "1"


def test_always_rule_bad_none_still_ends_as_add(harness):
    """An always-rule email whose reconcile answer is a none matching
    no active item must still end as add/update -- the always guarantee
    beats the demote-to-review rule."""
    fake_db, state = harness
    _set_settings(fake_db, always=["alerts@x"])
    state["emails"] = [
        make_email(1, sender="Alerts <alerts@x>", subject="Disk almost full")]
    state["llm_actions"] = [
        {"op": "none", "source_uid": "1", "item_id": 999,
         "reason": "Nothing to do"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "1")]
    assert recorded["decision"] == "track"
    (action,) = _applied_actions(fake_db)
    assert action["op"] == "add"
    assert action["title"] == "Disk almost full"


def test_tracked_email_dropped_by_reconcile_becomes_review(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100), make_email(101)]
    # Both tracked by triage (harness default); reconcile only acts on one.
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "source_uid": "100"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "100")]["decision"] == "track"
    dropped = recorded[(Config.IMAP_FOLDER, "101")]
    assert dropped["decision"] == "review"
    assert dropped["reason"] == "The LLM gave no action"
    # Still recorded processed: not stranded below the watermark.
    assert (ALICE, Config.IMAP_FOLDER, "101") in fake_db.processed


def test_none_without_matching_active_item_demotes_to_review(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100)]
    state["llm_actions"] = [
        {"op": "none", "source_uid": "100", "item_id": 999,
         "reason": "Nothing new here"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == "review"
    assert recorded["reason"] == "Nothing new here"
    assert _applied_actions(fake_db) == []


def test_none_matching_active_item_stays_tracked(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100)]
    state["llm_actions"] = [
        {"op": "none", "source_uid": "100", "item_id": 11,
         "reason": "Same alert still tracked"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == "track"
    (action,) = _applied_actions(fake_db)
    assert action["op"] == "none"


def test_resolved_alert_completes_its_item(harness):
    fake_db, state = harness
    state["emails"] = [
        make_email(100, subject="RESOLVED: Disk full on web-01")]
    state["llm_actions"] = [
        {"op": "complete", "item_id": 11, "source_uid": "100"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == "track"
    (action,) = _applied_actions(fake_db)
    assert action["op"] == "complete"
    assert action["item_id"] == 11


def test_critical_alert_recorded_high_priority(harness):
    fake_db, state = harness
    _set_settings(fake_db, alerts="critical", folders=["Alert"])
    state["emails"] = [
        make_email(100, folder="Alert", subject="CRITICAL: payments down")]
    state["triage_map"] = {
        ("Alert", "100"): {"decision": "track", "priority": "high",
                           "reason": "Critical alert: payments down"},
    }
    state["llm_actions"] = [
        {"op": "add", "title": "Payments down", "source_folder": "Alert",
         "source_uid": "100", "priority": "high"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[("Alert", "100")]
    assert recorded["decision"] == "track"
    assert recorded["priority"] == "high"
    (action,) = _applied_actions(fake_db)
    assert action["priority"] == "high"
    # The critical-only alert guidance reached the triage prompt.
    (call,) = state["triage_calls"]
    assert call["settings"].alerts == "critical"


def test_examples_instructions_and_titles_reach_triage(harness):
    fake_db, state = harness
    _set_settings(fake_db, instructions="Flag school mail")
    fake_db.examples = [
        {"sender": "News <n@x>", "subject": "Digest", "decision": "skip"}]
    state["emails"] = [make_email(100)]

    worker.run_once()

    (call,) = state["triage_calls"]
    assert call["examples"] == fake_db.examples
    assert call["settings"].instructions == "Flag school mail"
    assert call["active_titles"] == ["Alice item"]  # only this user's items


# --- Reconcile prompt/validator contract -------------------------------------

def test_reconcile_prompt_examples_pass_the_validator():
    """Parse the JSON examples out of RECONCILE_SYSTEM_PROMPT and run
    them through the validator, so prompt and code can't drift apart:
    every example must name its source email (and, for none, an item or
    a related email), and every example action must survive validation.
    """
    import json as _json

    prompt = worker.llm_client.RECONCILE_SYSTEM_PROMPT
    start = prompt.index("JSON format:\n") + len("JSON format:\n")
    examples, _end = _json.JSONDecoder().raw_decode(prompt[start:])
    assert isinstance(examples, list) and len(examples) >= 5
    for action in examples:
        assert action.get("source_folder") and action.get("source_uid"), action

    def item(id_):
        return {"id": id_, "title": f"Item {id_}", "due_bucket": "other",
                "due_date": None, "priority": "normal",
                "source_subject": "src"}

    tracked = [
        make_email(101, folder="INBOX"), make_email(102, folder="INBOX"),
        make_email(103, folder="INBOX"), make_email(104, folder="INBOX"),
        make_email(201, folder="Alert"), make_email(202, folder="Alert"),
        make_email(203, folder="Alert"), make_email(204, folder="Alert"),
    ]
    decisions = {
        worker._email_key(e): {"decision": "track", "priority": "normal",
                               "reason": "r"}
        for e in tracked
    }
    kept = worker._validate_reconcile_actions(
        [dict(a) for a in examples], tracked,
        [item(1), item(2), item(3), item(4)], set(), decisions)

    # Nothing dropped for missing fields.
    assert [a["op"] for a in kept] == [a["op"] for a in examples]
    assert decisions[("INBOX", "101")]["decision"] == "track"
    assert decisions[("Alert", "201")]["decision"] == "track"
    assert decisions[("Alert", "202")]["decision"] == "track"  # repeat
    # The fired+resolved pair (204 resolves the earlier 203) is skip.
    assert decisions[("Alert", "203")]["decision"] == "skip"
    assert decisions[("Alert", "204")]["decision"] == "skip"
    assert decisions[("Alert", "204")]["reason"] == "Fired and resolved"


def test_sourceless_complete_attributed_to_only_uncovered_email(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100), make_email(101)]
    state["llm_actions"] = [
        {"op": "add", "title": "T", "source_uid": "100"},
        {"op": "complete", "item_id": 11},  # no source named
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "100")]["decision"] == "track"
    # Attributed to the only uncovered email, not demoted to review.
    assert recorded[(Config.IMAP_FOLDER, "101")]["decision"] == "track"
    complete = [a for a in _applied_actions(fake_db)
                if a["op"] == "complete"][0]
    assert complete["source_uid"] == "101"
    assert complete["source_folder"] == Config.IMAP_FOLDER


def test_always_email_not_synthesized_while_sourceless_action_floats(harness):
    """Two uncovered tracked emails: the sourceless complete cannot be
    attributed, so the always-rule email must NOT get a synthesized add
    (the complete may be its) -- it is stored as review instead."""
    fake_db, state = harness
    _set_settings(fake_db, always=["alerts@x"])
    state["emails"] = [
        make_email(1, sender="Alerts <alerts@x>", subject="Disk almost full"),
        make_email(2, subject="Other task"),
    ]
    state["llm_actions"] = [{"op": "complete", "item_id": 11}]  # no source

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "review"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "review"
    ops = [a["op"] for a in _applied_actions(fake_db)]
    assert ops == ["complete"]  # no synthesized add


def test_two_adds_from_one_email_both_kept(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100)]
    state["llm_actions"] = [
        {"op": "add", "title": "First task", "source_uid": "100"},
        {"op": "add", "title": "Second task", "source_uid": "100"},
    ]

    worker.run_once()

    actions = _applied_actions(fake_db)
    assert [a["title"] for a in actions] == ["First task", "Second task"]
    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == "track"


# --- Fired/resolved/repeat within one chunk ----------------------------------

def test_fired_and_resolved_in_one_chunk_both_skip(harness):
    fake_db, state = harness
    _set_settings(fake_db, folders=["Alert"])
    state["emails"] = [
        make_email(1, folder="Alert", subject="CRITICAL: disk full"),
        make_email(2, folder="Alert", subject="RESOLVED: disk full"),
    ]
    state["llm_actions"] = [
        {"op": "add", "title": "Disk full", "priority": "high",
         "source_folder": "Alert", "source_uid": "1"},
        {"op": "none", "source_folder": "Alert", "source_uid": "2",
         "related_folder": "Alert", "related_uid": "1",
         "related_outcome": "resolved", "reason": "Disk freed up"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2"):
        email = recorded[("Alert", uid)]
        assert email["decision"] == "skip"
        assert email["reason"] == "Fired and resolved"
    # The add was suppressed: no item created for an alert that
    # already resolved within the chunk.
    assert [a["op"] for a in _applied_actions(fake_db)] == ["none"]
    assert fake_db.processed == {(ALICE, "Alert", "1"), (ALICE, "Alert", "2")}


def test_repeat_in_one_chunk_points_at_the_add(harness):
    fake_db, state = harness
    _set_settings(fake_db, folders=["Alert"])
    state["emails"] = [
        make_email(1, folder="Alert", subject="CRITICAL: disk full"),
        make_email(2, folder="Alert", subject="CRITICAL: disk full (still)"),
    ]
    state["llm_actions"] = [
        {"op": "add", "title": "Disk full", "priority": "high",
         "source_folder": "Alert", "source_uid": "1"},
        {"op": "none", "source_folder": "Alert", "source_uid": "2",
         "related_folder": "Alert", "related_uid": "1",
         "related_outcome": "repeat", "reason": "Same alert firing again"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[("Alert", "1")]["decision"] == "track"
    assert recorded[("Alert", "2")]["decision"] == "track"
    assert [a["op"] for a in _applied_actions(fake_db)] == ["add", "none"]


def test_repeat_pointing_at_email_without_add_is_review(harness):
    fake_db, state = harness
    _set_settings(fake_db, folders=["Alert"])
    state["emails"] = [
        make_email(1, folder="Alert", subject="CRITICAL: disk full"),
        make_email(2, folder="Alert", subject="CRITICAL: disk full (still)"),
    ]
    # The repeat's related email (1) has no kept add/update.
    state["llm_actions"] = [
        {"op": "none", "source_folder": "Alert", "source_uid": "2",
         "related_folder": "Alert", "related_uid": "1",
         "related_outcome": "repeat", "reason": "Same alert again"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[("Alert", "2")]["decision"] == "review"
    assert recorded[("Alert", "2")]["reason"] == "Same alert again"
    assert recorded[("Alert", "1")]["decision"] == "review"


def test_resolved_alert_without_item_is_skip(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100, subject="RESOLVED: disk full")]
    state["llm_actions"] = [
        {"op": "none", "source_uid": "100",
         "related_outcome": "resolved", "reason": "Disk alert resolved"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == "skip"
    assert recorded["reason"] == "Disk alert resolved"


def test_resolved_alert_without_item_is_skip_even_for_always_rule(harness):
    """A resolved-alert none with no item is stored skip with its
    reason -- also for always-rule emails (an always rule must not
    leave a resolved alert tracked-but-itemless)."""
    fake_db, state = harness
    _set_settings(fake_db, always=["alerts@x"])
    state["emails"] = [
        make_email(100, sender="Alerts <alerts@x>",
                   subject="RESOLVED: disk full")]
    state["llm_actions"] = [
        {"op": "none", "source_uid": "100",
         "related_outcome": "resolved", "reason": "Disk alert resolved"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == "skip"
    assert recorded["reason"] == "Disk alert resolved"
    assert [a["op"] for a in _applied_actions(fake_db)] == ["none"]


def test_resolved_alert_completes_item_with_always_rule(harness):
    """With an always rule: the completion stands, no extra item is
    synthesized and the email is not demoted."""
    fake_db, state = harness
    _set_settings(fake_db, always=["alerts@x"])
    state["emails"] = [
        make_email(100, sender="Alerts <alerts@x>",
                   subject="RESOLVED: disk full")]
    state["llm_actions"] = [
        {"op": "complete", "item_id": 11, "source_uid": "100"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)[(Config.IMAP_FOLDER, "100")]
    assert recorded["decision"] == "track"
    assert [a["op"] for a in _applied_actions(fake_db)] == ["complete"]


def test_reconcile_too_long_email_recorded_review_others_saved(harness):
    fake_db, state = harness
    state["emails"] = [make_email(100), make_email(101)]
    state["llm_too_long"] = {(Config.IMAP_FOLDER, "101")}
    state["llm_actions"] = [
        {"op": "add", "title": "Task", "source_uid": "100"}]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "100")]["decision"] == "track"
    too_long = recorded[(Config.IMAP_FOLDER, "101")]
    assert too_long["decision"] == "review"
    assert too_long["reason"] == "The LLM response was too long for this email"
    assert fake_db.processed == {
        (ALICE, Config.IMAP_FOLDER, "100"), (ALICE, Config.IMAP_FOLDER, "101")}


# --- Chunked processing -------------------------------------------------------

def test_sort_emails_oldest_first_uid_order_within_folder():
    def em(uid, folder, dt):
        email = make_email(uid, folder=folder)
        email["date"] = dt
        return email

    emails = [
        em(10, "INBOX", datetime(2026, 1, 5, tzinfo=timezone.utc)),
        em(9, "INBOX", datetime(2026, 1, 1, tzinfo=timezone.utc)),
        em(11, "INBOX", datetime(2026, 1, 3, tzinfo=timezone.utc)),
        em(1, "Alert", None),
        em(2, "Alert", datetime(2026, 1, 3, 9, 0)),  # naive: treated as UTC
    ]
    ordered = worker._sort_emails_for_processing(emails)
    keys = [(e["folder"], e["uid"]) for e in ordered]
    # INBOX stays UID-ascending despite out-of-order dates (uid 11's
    # Jan 3 date must not jump it ahead of uid 10's Jan 5, or chunk
    # saving could strand uid 9/10 below the watermark); missing-date
    # Alert mail sorts last, still UID-ordered.
    assert keys == [
        ("INBOX", "9"), ("INBOX", "10"), ("INBOX", "11"),
        ("Alert", "1"), ("Alert", "2"),
    ]


def test_failing_second_chunk_keeps_first_saved_and_watermark_safe(
        harness, monkeypatch):
    fake_db, state = harness
    monkeypatch.setattr(Config, "TRIAGE_BATCH_SIZE", 2)
    state["emails"] = [make_email(i) for i in (1, 2, 3, 4)]
    state["triage_fail_uids"] = {"3"}  # second chunk blows up
    state["llm_actions"] = []

    worker.run_once()

    # First chunk saved; the run stopped with the error recorded.
    assert fake_db.processed == {
        (ALICE, Config.IMAP_FOLDER, "1"), (ALICE, Config.IMAP_FOLDER, "2")}
    run = list(fake_db.runs.values())[0]
    assert run["emails_processed"] == 2
    assert "triage boom" in run["error"]

    # Next cycle the failed chunk's emails are fetched again -- none
    # skipped by the watermark -- and everything ends up recorded.
    state["triage_fail_uids"] = set()
    worker.run_once()
    assert fake_db.processed == {
        (ALICE, Config.IMAP_FOLDER, str(i)) for i in (1, 2, 3, 4)}


# --- Fired / resolved / fired again -------------------------------------------

@pytest.mark.parametrize("always", [False, True])
def test_fired_resolved_fired_again_moves_the_add(harness, always):
    """1 FIRING, 2 RESOLVED, 3 FIRING again (as a repeat none pointing
    at 1): the pair (1, 2) is skip, and the suppressed add moves to
    email 3 so the re-firing alert gets its item."""
    fake_db, state = harness
    settings = {"folders": ["Alert"]}
    if always:
        settings["always"] = ["alerts@x"]
    _set_settings(fake_db, **settings)
    sender = "Alerts <alerts@x>" if always else "Mon <m@x>"
    state["emails"] = [
        make_email(1, folder="Alert", sender=sender, subject="FIRING: disk full"),
        make_email(2, folder="Alert", sender=sender, subject="RESOLVED: disk full"),
        make_email(3, folder="Alert", sender=sender, subject="FIRING: disk full"),
    ]
    state["llm_actions"] = [
        {"op": "add", "title": "Disk full", "priority": "high",
         "source_folder": "Alert", "source_uid": "1"},
        {"op": "none", "source_folder": "Alert", "source_uid": "2",
         "related_folder": "Alert", "related_uid": "1",
         "related_outcome": "resolved", "reason": "Disk freed"},
        {"op": "none", "source_folder": "Alert", "source_uid": "3",
         "related_folder": "Alert", "related_uid": "1",
         "related_outcome": "repeat", "reason": "Firing again"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2"):
        assert recorded[("Alert", uid)]["decision"] == "skip"
        assert recorded[("Alert", uid)]["reason"] == "Fired and resolved"
    assert recorded[("Alert", "3")]["decision"] == "track"
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    # The suppressed add moved to the re-firing email, subject included.
    assert adds[0]["source_folder"] == "Alert"
    assert adds[0]["source_uid"] == "3"
    assert adds[0]["source_subject"] == "FIRING: disk full"


def test_fired_twice_then_resolved_all_skip(harness):
    """1 FIRING (add), 2 FIRING (repeat -> 1), 3 RESOLVED (-> 1): the
    repeat comes before the resolving email, so all three are skip."""
    fake_db, state = harness
    _set_settings(fake_db, folders=["Alert"])
    state["emails"] = [
        make_email(1, folder="Alert", subject="FIRING: disk full"),
        make_email(2, folder="Alert", subject="FIRING: disk full"),
        make_email(3, folder="Alert", subject="RESOLVED: disk full"),
    ]
    state["llm_actions"] = [
        {"op": "add", "title": "Disk full", "priority": "high",
         "source_folder": "Alert", "source_uid": "1"},
        {"op": "none", "source_folder": "Alert", "source_uid": "2",
         "related_folder": "Alert", "related_uid": "1",
         "related_outcome": "repeat", "reason": "Same alert"},
        {"op": "none", "source_folder": "Alert", "source_uid": "3",
         "related_folder": "Alert", "related_uid": "1",
         "related_outcome": "resolved", "reason": "Freed"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2", "3"):
        assert recorded[("Alert", uid)]["decision"] == "skip"
        assert recorded[("Alert", uid)]["reason"] == "Fired and resolved"
    assert [a for a in _applied_actions(fake_db) if a["op"] == "add"] == []


# --- Resolved none naming an email with a kept update -------------------------

@pytest.mark.parametrize("always", [False, True])
def test_resolved_naming_an_update_becomes_complete(harness, always):
    """Email 1 updates item 11; email 2 resolves it (none related to 1):
    a complete of item 11 sourced at email 2, both emails track."""
    fake_db, state = harness
    settings = {}
    if always:
        settings["always"] = ["mon@x"]
    _set_settings(fake_db, **settings)
    sender = "Mon <mon@x>" if always else "Mon <m@x>"
    state["emails"] = [
        make_email(1, sender=sender, subject="Disk at 95%"),
        make_email(2, sender=sender, subject="RESOLVED: disk back to 40%"),
    ]
    state["llm_actions"] = [
        {"op": "update", "item_id": 11, "priority": "high", "source_uid": "1"},
        {"op": "none", "source_uid": "2", "related_uid": "1",
         "related_outcome": "resolved", "reason": "Back to normal"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "track"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    completes = [a for a in _applied_actions(fake_db) if a["op"] == "complete"]
    assert len(completes) == 1
    assert completes[0]["item_id"] == 11
    assert completes[0]["source_uid"] == "2"
    assert completes[0]["source_folder"] == Config.IMAP_FOLDER


def test_resolved_naming_a_multi_update_is_review(harness):
    """Email 1 updates two items; email 2's resolved none can't tell
    which one it resolves, so email 2 is review (email 1 stays track)."""
    fake_db, state = harness
    fake_db.items.append(
        {"id": 12, "user_id": ALICE, "title": "Second item",
         "due_bucket": "other", "due_date": None})
    state["emails"] = [make_email(1), make_email(2)]
    state["llm_actions"] = [
        {"op": "update", "item_id": 11, "source_uid": "1"},
        {"op": "update", "item_id": 12, "source_uid": "1"},
        {"op": "none", "source_uid": "2", "related_uid": "1",
         "related_outcome": "resolved", "reason": "All clear"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "track"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "review"
    assert [a for a in _applied_actions(fake_db)
            if a["op"] == "complete"] == []


# --- Item closed within the chunk ---------------------------------------------

@pytest.mark.parametrize("always", [False, True])
def test_none_before_closer_fine_and_refire_after_gets_new_item(harness, always):
    """Item 11 is active. 1: none (item 11); 2: complete 11; 3: none
    (item 11). Email 1 is before the closing email, so its none still
    covers it; email 3 is after it -- the alert is firing again, so it
    gets a new item from its subject at its triage priority."""
    fake_db, state = harness
    settings = {}
    if always:
        settings["always"] = ["mon@x"]
    _set_settings(fake_db, **settings)
    sender = "Mon <mon@x>" if always else "Mon <m@x>"
    state["emails"] = [
        make_email(1, sender=sender, subject="FIRING: disk full"),
        make_email(2, sender=sender, subject="RESOLVED: disk full"),
        make_email(3, sender=sender, subject="FIRING: disk full"),
    ]
    state["triage_map"] = {
        (Config.IMAP_FOLDER, "3"): {"decision": "track", "priority": "high",
                                    "reason": "Firing again"}}
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "none", "item_id": 11, "source_uid": "3",
         "reason": "Alert firing again"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2", "3"):
        assert recorded[(Config.IMAP_FOLDER, uid)]["decision"] == "track"
    completes = [a for a in _applied_actions(fake_db) if a["op"] == "complete"]
    assert [(a["item_id"], a["source_uid"]) for a in completes] == [(11, "2")]
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    # The new item came from email 3: subject as title, triage priority.
    assert adds[0]["source_uid"] == "3"
    assert adds[0]["title"] == "FIRING: disk full"
    assert adds[0]["priority"] == "high"
    assert adds[0]["source_subject"] == "FIRING: disk full"


@pytest.mark.parametrize("always", [False, True])
def test_repeat_after_converted_complete_refires(harness, always):
    """1 updates item 11; 2 resolves it (none -> complete sourced at
    2); 3 repeats 1. Email 3 relies on item 11 through email 1's
    update, but item 11 closed at email 2 -- email 3 is firing again
    and gets a new item from its subject."""
    fake_db, state = harness
    settings = {}
    if always:
        settings["always"] = ["mon@x"]
    _set_settings(fake_db, **settings)
    sender = "Mon <mon@x>" if always else "Mon <m@x>"
    state["emails"] = [
        make_email(1, sender=sender, subject="Disk at 95%"),
        make_email(2, sender=sender, subject="RESOLVED: disk back to 40%"),
        make_email(3, sender=sender, subject="FIRING: disk at 99%"),
    ]
    state["triage_map"] = {
        (Config.IMAP_FOLDER, "3"): {"decision": "track", "priority": "low",
                                    "reason": "Firing again"}}
    state["llm_actions"] = [
        {"op": "update", "item_id": 11, "priority": "high", "source_uid": "1"},
        {"op": "none", "source_uid": "2", "related_uid": "1",
         "related_outcome": "resolved", "reason": "Back to normal"},
        {"op": "none", "source_uid": "3", "related_uid": "1",
         "related_outcome": "repeat", "reason": "Firing again"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2", "3"):
        assert recorded[(Config.IMAP_FOLDER, uid)]["decision"] == "track"
    completes = [a for a in _applied_actions(fake_db) if a["op"] == "complete"]
    assert [(a["item_id"], a["source_uid"]) for a in completes] == [(11, "2")]
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    assert adds[0]["source_uid"] == "3"
    assert adds[0]["title"] == "FIRING: disk at 99%"
    assert adds[0]["priority"] == "low"


def test_later_none_shares_the_refire_item(harness):
    """Case (a) plus a fourth none for the closed item: email 4 shares
    email 3's new item instead of creating another one."""
    fake_db, state = harness
    state["emails"] = [
        make_email(1, subject="FIRING: disk full"),
        make_email(2, subject="RESOLVED: disk full"),
        make_email(3, subject="FIRING: disk full"),
        make_email(4, subject="FIRING: disk full"),
    ]
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "none", "item_id": 11, "source_uid": "3",
         "reason": "Alert firing again"},
        {"op": "none", "item_id": 11, "source_uid": "4",
         "reason": "Alert still firing"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2", "3", "4"):
        assert recorded[(Config.IMAP_FOLDER, uid)]["decision"] == "track"
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    assert adds[0]["source_uid"] == "3"
    # Email 4's none now points at the email holding the shared item.
    (none4,) = [a for a in _applied_actions(fake_db)
                if a["op"] == "none" and a.get("source_uid") == "4"]
    assert none4["related_uid"] == "3"
    assert none4["related_folder"] == Config.IMAP_FOLDER


def test_repeat_of_refire_email_shares_its_item(harness):
    """Case (b) plus email 4 repeating email 3 (not email 1): at
    repeat-validation time email 3 had no add yet, but once email 3
    gets the re-fire item, email 4 shares it and stays track."""
    fake_db, state = harness
    state["emails"] = [
        make_email(1, subject="Disk at 95%"),
        make_email(2, subject="RESOLVED: disk back to 40%"),
        make_email(3, subject="FIRING: disk at 99%"),
        make_email(4, subject="FIRING: disk at 98%"),
    ]
    state["llm_actions"] = [
        {"op": "update", "item_id": 11, "priority": "high", "source_uid": "1"},
        {"op": "none", "source_uid": "2", "related_uid": "1",
         "related_outcome": "resolved", "reason": "Back to normal"},
        {"op": "none", "source_uid": "3", "related_uid": "1",
         "related_outcome": "repeat", "reason": "Firing again"},
        {"op": "none", "source_uid": "4", "related_uid": "3",
         "related_outcome": "repeat", "reason": "Same firing"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2", "3", "4"):
        assert recorded[(Config.IMAP_FOLDER, uid)]["decision"] == "track"
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    assert adds[0]["source_uid"] == "3"


def test_none_relying_on_sourceless_closer_is_review(harness):
    """Email 1's none matches item 11, but item 11 is closed by a
    sourceless complete whose position in the chunk is unknowable:
    email 1 is recorded review."""
    fake_db, state = harness
    state["emails"] = [make_email(1), make_email(2)]
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11},  # no source named
        {"op": "add", "title": "Other task", "source_uid": "2"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "review"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    completes = [a for a in _applied_actions(fake_db) if a["op"] == "complete"]
    assert len(completes) == 1
    assert completes[0]["item_id"] == 11
    assert "source_uid" not in completes[0]


# --- Resolved none naming a later email ---------------------------------------

@pytest.mark.parametrize("always", [False, True])
def test_resolved_naming_a_later_email_is_ignored(harness, always):
    """Email 1 'resolves' email 2, but email 2 comes after email 1:
    an alert cannot resolve before it fires. The relation is ignored
    -- email 1 is skip (resolved, no item) and email 2 keeps its add."""
    fake_db, state = harness
    settings = {}
    if always:
        settings["always"] = ["mon@x"]
    _set_settings(fake_db, **settings)
    sender = "Mon <mon@x>" if always else "Mon <m@x>"
    state["emails"] = [
        make_email(1, sender=sender, subject="RESOLVED: disk full"),
        make_email(2, sender=sender, subject="FIRING: disk full"),
    ]
    state["llm_actions"] = [
        {"op": "none", "source_uid": "1", "related_uid": "2",
         "related_outcome": "resolved", "reason": "Disk alert resolved"},
        {"op": "add", "title": "Disk full", "priority": "high",
         "source_uid": "2"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "skip"
    assert recorded[(Config.IMAP_FOLDER, "1")]["reason"] == "Disk alert resolved"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    assert adds[0]["source_uid"] == "2"
    # The relation was dropped from the kept none.
    (none1,) = [a for a in _applied_actions(fake_db)
                if a["op"] == "none" and a.get("source_uid") == "1"]
    assert "related_uid" not in none1
    assert "related_outcome" not in none1


def test_resolved_naming_a_later_update_email_is_ignored(harness):
    """Same reversal, but the later email updates an item: no complete
    is synthesized from the earlier 'resolution'."""
    fake_db, state = harness
    state["emails"] = [
        make_email(1, subject="RESOLVED: disk back to 40%"),
        make_email(2, subject="Disk at 95%"),
    ]
    state["llm_actions"] = [
        {"op": "none", "source_uid": "1", "related_uid": "2",
         "related_outcome": "resolved", "reason": "Back to normal"},
        {"op": "update", "item_id": 11, "priority": "high", "source_uid": "2"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "skip"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    assert [a for a in _applied_actions(fake_db)
            if a["op"] == "complete"] == []
    updates = [a for a in _applied_actions(fake_db) if a["op"] == "update"]
    assert len(updates) == 1


# --- Update on an item closed within the chunk --------------------------------

@pytest.mark.parametrize("always", [False, True])
def test_update_after_closer_becomes_add(harness, always):
    """Item 11 active. 1: none (item 11); 2: complete 11; 3: update
    11. The update comes after the closing email -- the alert is
    firing again, so it becomes an add from email 3 keeping the
    update's title/description/due_date/priority."""
    fake_db, state = harness
    settings = {}
    if always:
        settings["always"] = ["mon@x"]
    _set_settings(fake_db, **settings)
    sender = "Mon <mon@x>" if always else "Mon <m@x>"
    state["emails"] = [
        make_email(1, sender=sender, subject="FIRING: disk full"),
        make_email(2, sender=sender, subject="RESOLVED: disk full"),
        make_email(3, sender=sender, subject="FIRING: disk full"),
    ]
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "update", "item_id": 11, "source_uid": "3",
         "title": "Disk full again", "description": "At 99%",
         "due_date": "2026-01-20", "priority": "high"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2", "3"):
        assert recorded[(Config.IMAP_FOLDER, uid)]["decision"] == "track"
    assert [a for a in _applied_actions(fake_db) if a["op"] == "update"] == []
    completes = [a for a in _applied_actions(fake_db) if a["op"] == "complete"]
    assert [(a["item_id"], a["source_uid"]) for a in completes] == [(11, "2")]
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    assert adds[0]["source_uid"] == "3"
    assert adds[0]["title"] == "Disk full again"
    assert adds[0]["description"] == "At 99%"
    assert adds[0]["due_date"] == "2026-01-20"
    assert adds[0]["priority"] == "high"


def test_update_after_closer_without_title_uses_subject(harness):
    """The converted add takes the email's subject when the update
    carries no title."""
    fake_db, state = harness
    state["emails"] = [
        make_email(1, subject="FIRING: disk full"),
        make_email(2, subject="RESOLVED: disk full"),
        make_email(3, subject="FIRING: disk at 99%"),
    ]
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "update", "item_id": 11, "source_uid": "3", "priority": "low"},
    ]

    worker.run_once()

    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    assert adds[0]["title"] == "FIRING: disk at 99%"
    assert adds[0]["priority"] == "low"


def test_update_after_closer_shares_replacement_item(harness):
    """Email 3's none already produced the replacement item for the
    closed item 11; email 4's later update of item 11 must not add a
    second one -- email 4 is a repeat of email 3's item."""
    fake_db, state = harness
    state["emails"] = [
        make_email(1, subject="FIRING: disk full"),
        make_email(2, subject="RESOLVED: disk full"),
        make_email(3, subject="FIRING: disk full"),
        make_email(4, subject="FIRING: disk full"),
    ]
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "none", "item_id": 11, "source_uid": "3",
         "reason": "Alert firing again"},
        {"op": "update", "item_id": 11, "source_uid": "4",
         "title": "Disk full again", "priority": "high"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    for uid in ("1", "2", "3", "4"):
        assert recorded[(Config.IMAP_FOLDER, uid)]["decision"] == "track"
    assert [a for a in _applied_actions(fake_db) if a["op"] == "update"] == []
    adds = [a for a in _applied_actions(fake_db) if a["op"] == "add"]
    assert len(adds) == 1
    assert adds[0]["source_uid"] == "3"
    assert adds[0]["title"] == "FIRING: disk full"
    (none4,) = [a for a in _applied_actions(fake_db)
                if a["op"] == "none" and a.get("source_uid") == "4"]
    assert none4["related_uid"] == "3"


def test_update_before_closer_applied_before_complete(harness):
    """The LLM listed the complete before the update, but the update
    email comes first: the update is kept and applied first."""
    fake_db, state = harness
    state["emails"] = [
        make_email(1, subject="Disk at 95%"),
        make_email(2, subject="RESOLVED: disk back to 40%"),
    ]
    state["llm_actions"] = [
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "update", "item_id": 11, "source_uid": "1",
         "title": "Disk full renamed", "priority": "low"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "track"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    assert [a for a in _applied_actions(fake_db) if a["op"] == "add"] == []
    ops = [(a["op"], a.get("source_uid")) for a in _applied_actions(fake_db)]
    assert ops.index(("update", "1")) < ops.index(("complete", "2"))


def test_update_from_closing_email_applied_before_complete(harness):
    """Email 2 both updates and completes item 11 (listed complete
    first): the update is kept and applied before the complete."""
    fake_db, state = harness
    state["emails"] = [
        make_email(1, subject="FIRING: disk full"),
        make_email(2, subject="RESOLVED: disk back to 40%"),
    ]
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "update", "item_id": 11, "source_uid": "2",
         "title": "Disk full, final update", "priority": "normal"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "track"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    assert [a for a in _applied_actions(fake_db) if a["op"] == "add"] == []
    ops = [(a["op"], a.get("source_uid")) for a in _applied_actions(fake_db)]
    assert ops.index(("update", "2")) < ops.index(("complete", "2"))


def test_update_on_sourceless_closed_item_is_review(harness):
    """Item 11 is closed by a sourceless complete, so email 1's
    update cannot be ordered against the closer: the update is
    dropped and email 1 (which relied on it) is review."""
    fake_db, state = harness
    state["emails"] = [make_email(1), make_email(2)]
    state["llm_actions"] = [
        {"op": "update", "item_id": 11, "source_uid": "1", "priority": "high"},
        {"op": "complete", "item_id": 11},  # no source named
        {"op": "add", "title": "Second task", "source_uid": "2"},
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "review"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    assert [a for a in _applied_actions(fake_db) if a["op"] == "update"] == []
    completes = [a for a in _applied_actions(fake_db) if a["op"] == "complete"]
    assert len(completes) == 1
    assert "source_uid" not in completes[0]


def test_sourceless_update_on_closed_item_dropped(harness):
    """A sourceless update of an item closed in this chunk has no
    determinable position: it is dropped; the other emails are
    unaffected."""
    fake_db, state = harness
    state["emails"] = [make_email(1), make_email(2)]
    state["llm_actions"] = [
        {"op": "none", "item_id": 11, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": 11, "source_uid": "2"},
        {"op": "update", "item_id": 11, "title": "No source"},  # sourceless
    ]

    worker.run_once()

    recorded = _recorded_by_key(fake_db)
    assert recorded[(Config.IMAP_FOLDER, "1")]["decision"] == "track"
    assert recorded[(Config.IMAP_FOLDER, "2")]["decision"] == "track"
    assert [a for a in _applied_actions(fake_db) if a["op"] == "update"] == []
    completes = [a for a in _applied_actions(fake_db) if a["op"] == "complete"]
    assert [(a["item_id"], a["source_uid"]) for a in completes] == [(11, "2")]


# --- Randomized invariant -----------------------------------------------------

def test_validator_randomized_invariant_holds():
    """Random action lists over random chunks: the validator must never
    crash, every email must end with a decision, and any email stored
    "track" must be spoken for by a kept action (named add/update/
    cancel/complete -- an update only while its item is still open
    at its position -- a valid none whose anchors are visible at its
    position -- an item closed in this chunk does not count for
    emails after the closing one -- or a none related to a kept
    add/update)."""
    import random

    rng = random.Random(20261223)
    folders = ["INBOX", "Alert"]
    for trial in range(300):
        n = rng.randint(1, 5)
        tracked = [
            make_email(100 + i, folder=rng.choice(folders), subject=f"S{i}")
            for i in range(n)
        ]
        items = [
            {"id": 10 + j, "title": f"Item {j}", "due_bucket": "other",
             "due_date": None, "priority": "normal", "source_subject": "x"}
            for j in range(rng.randint(0, 3))
        ]
        always_keys = {
            worker._email_key(e) for e in tracked if rng.random() < 0.25}
        decisions = {
            worker._email_key(e): {"decision": "track", "priority": "normal",
                                   "reason": "r"}
            for e in tracked
        }
        actions = []
        for _ in range(rng.randint(0, 8)):
            op = rng.choice(["add", "update", "cancel", "complete", "none"])
            action = {"op": op}
            if rng.random() < 0.85:
                target = rng.choice(tracked)
                action["source_uid"] = str(target["uid"])
                if rng.random() < 0.85:
                    action["source_folder"] = target["folder"]
            if op in ("update", "cancel", "complete", "none") \
                    and rng.random() < 0.8:
                action["item_id"] = rng.choice([10, 11, 12, 999, None])
            if op == "add":
                action["title"] = "T"
            if op == "none":
                if rng.random() < 0.6:
                    rel = rng.choice(tracked)
                    action["related_uid"] = str(rel["uid"])
                    if rng.random() < 0.85:
                        action["related_folder"] = rel["folder"]
                    action["related_outcome"] = rng.choice(
                        ["repeat", "resolved", "resolved", "bogus"])
                if rng.random() < 0.7:
                    action["reason"] = rng.choice(["why", "", "Resolved x"])
                if items and rng.random() < 0.3:
                    action["title"] = rng.choice(items)["title"]
            actions.append(action)
        # Deliberately plant a closure pattern (a complete of an
        # active item at an earlier email, a none relying on that
        # item at a later one) so the in-chunk visibility rule is
        # exercised; half the time the closer is sourceless.
        if items and n >= 2 and rng.random() < 0.5:
            ci, ei = sorted(rng.sample(range(n), 2))
            closer = {"op": "complete", "item_id": items[0]["id"]}
            if rng.random() < 0.5:
                closer["source_folder"] = tracked[ci]["folder"]
                closer["source_uid"] = str(tracked[ci]["uid"])
            actions.append(closer)
            actions.append({
                "op": "none", "item_id": items[0]["id"],
                "source_folder": tracked[ei]["folder"],
                "source_uid": str(tracked[ei]["uid"]),
                "reason": "still firing"})
        # Plant close-then-update patterns too (either orientation;
        # closer sometimes sourceless, update sometimes sourceless).
        if items and n >= 2 and rng.random() < 0.5:
            ci, ei = rng.sample(range(n), 2)
            closer = {"op": rng.choice(["complete", "cancel"]),
                      "item_id": items[0]["id"]}
            if rng.random() < 0.5:
                closer["source_folder"] = tracked[ci]["folder"]
                closer["source_uid"] = str(tracked[ci]["uid"])
            upd = {"op": "update", "item_id": items[0]["id"]}
            if rng.random() < 0.75:
                upd["source_folder"] = tracked[ei]["folder"]
                upd["source_uid"] = str(tracked[ei]["uid"])
            if rng.random() < 0.5:
                upd["title"] = "Updated title"
            if rng.random() < 0.5:
                upd["priority"] = rng.choice(["high", "low", "bogus"])
            actions.append(closer)
            actions.append(upd)

        kept = worker._validate_reconcile_actions(
            actions, tracked, items, always_keys, decisions)

        tracked_set = {worker._email_key(e) for e in tracked}
        for key in tracked_set:
            decision = decisions[key]
            assert decision["decision"] in ("track", "skip", "review"), \
                (trial, key, decision)
            assert decision.get("reason") is not None

        # Recompute the invariant independently from the kept actions.
        # Visibility mirrors phase 5: an item closed by a kept
        # complete/cancel in this chunk counts only for emails at or
        # before the closing email's position; an item closed only by
        # a sourceless closer counts for nobody.
        position_of = {worker._email_key(e): i
                       for i, e in enumerate(tracked)}
        add_sources = set()
        updates_by_rel = {}
        closing_pos = {}
        closing_unknown = set()
        for a in kept:
            op = str(a.get("op") or "").strip().lower()
            src = None
            if a.get("source_folder") and a.get("source_uid") is not None:
                src = (str(a["source_folder"]), str(a["source_uid"]))
            if src is not None and op in ("add", "update", "cancel", "complete"):
                if op == "add":
                    add_sources.add(src)
                    assert src in tracked_set, (trial, a)
                if op == "update":
                    updates_by_rel.setdefault(src, set()).add(
                        worker._normalize_item_id(a.get("item_id")))
            if op in ("complete", "cancel"):
                iid = worker._normalize_item_id(a.get("item_id"))
                if iid is not None:
                    if src is not None and src in position_of:
                        p = position_of[src]
                        if iid not in closing_pos or p < closing_pos[iid]:
                            closing_pos[iid] = p
                    else:
                        closing_unknown.add(iid)
        closing_unknown -= set(closing_pos)

        def _visible(iid, pos):
            if iid in closing_pos:
                return pos <= closing_pos[iid]
            return iid not in closing_unknown

        # Named = spoken for by a kept add/cancel/complete, or by an
        # update whose item is still open at that email's position.
        named = set()
        for a in kept:
            op = str(a.get("op") or "").strip().lower()
            if not a.get("source_folder") or a.get("source_uid") is None:
                continue
            src = (str(a["source_folder"]), str(a["source_uid"]))
            if op in ("add", "cancel", "complete"):
                named.add(src)
            elif op == "update":
                iid = worker._normalize_item_id(a.get("item_id"))
                if src in position_of and _visible(iid, position_of[src]):
                    named.add(src)

        active_ids = {worker._normalize_item_id(i["id"]) for i in items}
        ids_by_title = {}
        for i in items:
            ids_by_title.setdefault(
                i["title"].strip().lower(), set()).add(
                    worker._normalize_item_id(i["id"]))
        valid_none = set()
        for a in kept:
            if str(a.get("op") or "").strip().lower() != "none":
                continue
            if not a.get("source_folder") or a.get("source_uid") is None:
                continue
            src = (str(a["source_folder"]), str(a["source_uid"]))
            if src not in position_of:
                continue
            rel = None
            rel_uid = a.get("related_uid")
            if rel_uid is not None and str(rel_uid).strip() != "":
                rel_folder = a.get("related_folder")
                if isinstance(rel_folder, str) and rel_folder.strip():
                    rel = (rel_folder.strip(), str(rel_uid))
                else:
                    candidates = [
                        worker._email_key(e) for e in tracked
                        if str(e["uid"]) == str(rel_uid)]
                    if len(candidates) == 1:
                        rel = candidates[0]
            if rel is not None and rel != src and rel in tracked_set \
                    and rel in add_sources:
                valid_none.add(src)
                continue
            anchors = set()
            named_id = worker._normalize_item_id(a.get("item_id"))
            if named_id is not None:
                if named_id in active_ids:
                    anchors.add(named_id)
            elif isinstance(a.get("title"), str) and a["title"].strip():
                anchors |= ids_by_title.get(a["title"].strip().lower(), set())
            if rel is not None and rel != src and rel in tracked_set:
                anchors |= updates_by_rel.get(rel, set())
            if any(_visible(iid, position_of[src]) for iid in anchors):
                valid_none.add(src)
        for key in tracked_set:
            if decisions[key]["decision"] == "track":
                assert key in named or key in valid_none, (
                    trial, key, decisions[key], kept, actions)
