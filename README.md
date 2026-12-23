# AI Inbox Worker

Background worker that reads emails via IMAP, sends them to a local LLM, and maintains a reconciled list of action items in MariaDB.

## Architecture

```
IMAP ──► Python Worker ──► LLM (llama.cpp)
              │
              ▼
         MariaDB ◄── Roundcube Plugin (reads items for display)
```

The worker runs in a loop (default: every 15 minutes), serving **one mailbox**:

1. Resolves which Roundcube user (`users.user_id`) this mailbox belongs to
2. Recalculates `due_bucket` from stored `due_date`s (so "today"/"tomorrow" never go stale)
3. Fetches the oldest not-yet-processed emails (a backlog drains over several runs)
4. Sends new emails + this user's current items to the LLM
5. LLM returns JSON actions (add/update/cancel/complete) with `due_date`s; the worker computes `due_bucket`s in code
6. Applies the actions **and** records the emails as processed in a single database transaction — if the LLM or applying actions fails, nothing is recorded and the same emails are retried next cycle

## Serving several users

**Run one worker instance per mailbox.** There is deliberately no
multi-mailbox scanning in one process: each instance has its own
`IMAP_USER`/`IMAP_PASSWORD` (and usually `ROUNDCUBE_USER`), resolves its
own `user_id` from Roundcube's `users` table, and scopes every query by
that `user_id`. One user's items are never sent to another user's LLM
prompt and cannot be changed by another user's worker.

In Docker Compose that means one `ai-inbox` service per user (different
`container_name`, credentials, and `ROUNDCUBE_USER`); in Kubernetes, one
Deployment/ConfigMap/Secret set per user.

If no Roundcube user matches (Roundcube creates the `users` row at first
login, so a brand-new mailbox may not have one yet) or **several** match,
the worker processes no mail that cycle, logs why, and retries next cycle.
Set `ROUNDCUBE_MAIL_HOST` if the same username exists for several mail
hosts and needs disambiguating.

## Setup

### 1. Build the image

```bash
make build
```

### 2. Add to your docker-compose

Merge the `ai-inbox` service from `docker-compose.yml` into your existing compose file (one service per mailbox, see above).

### 3. Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `IMAP_HOST` | `localhost` | IMAP server host |
| `IMAP_PORT` | `993` | IMAP port |
| `IMAP_USER` | — | IMAP username |
| `IMAP_PASSWORD` | — | IMAP password |
| `IMAP_FOLDER` | `INBOX` | Folder to monitor |
| `IMAP_USE_SSL` | `true` | Use TLS for IMAP |
| `LLM_API_URL` | `https://llm.example.com/qwen/v1` | LLM endpoint |
| `LLM_API_KEY` | — | Bearer token |
| `LLM_MODEL` | `qwen` | Model name |
| `LLM_TIMEOUT` | `600` | LLM request timeout (seconds) |
| `LLM_MAX_TOKENS` | `4096` | Max LLM response tokens |
| `LLM_TEMPERATURE` | `0.1` | LLM temperature |
| `LLM_MAX_RETRIES` | `3` | LLM call retries |
| `LLM_RETRY_DELAY` | `15` | Base retry delay (seconds, doubles each retry) |
| `DB_HOST` | `mysql` | MariaDB host |
| `DB_PORT` | `3306` | MariaDB port |
| `DB_NAME` | `roundcubemail` | Database name (also holds Roundcube's `users` table) |
| `DB_USER` | `roundcube` | DB user |
| `DB_PASSWORD` | — | DB password |
| `ROUNDCUBE_USER` | `IMAP_USER` | Username matched against `users.username` to resolve this worker's `user_id`. Set only if it differs from the IMAP login |
| `ROUNDCUBE_MAIL_HOST` | *(unset)* | Optional: also match `users.mail_host`. Only needed if a username is ambiguous |
| `ROUNDCUBE_DB_PREFIX` | *(empty)* | Optional prefix for the Roundcube `users` table only (e.g. `rc_`). The `ai_inbox_*` tables are always unprefixed |
| `BACKFILL_NULL_USER_ROWS` | `false` | **Upgrade only:** assign pre-existing `user_id IS NULL` rows to this worker's user. See "Upgrading" — only safe if this worker's mailbox was the only writer to the database |
| `TIMEZONE` | `UTC` | IANA timezone defining "today" for due dates/buckets, e.g. `America/Chicago` |
| `LOOKBACK_DAYS` | `7` | First-run baseline window: on a user's first run only mail newer than this is imported. After that, unprocessed mail is fetched by UID regardless of age, so a backlog that ages past this window during an outage is not stranded |
| `POLL_INTERVAL` | `900` | Seconds between runs |
| `MAX_EMAILS_PER_RUN` | `50` | Max emails processed per cycle (oldest unprocessed first) |
| `MAX_EMAIL_CHARS` | `3000` | Per-email body truncation for the LLM |

### 4. Kubernetes deployment

Apply the ConfigMap and Deployment:

```bash
kubectl -n roundcube apply -f k8s/configmap.yaml
kubectl -n roundcube apply -f k8s/deployment.yaml
```

Create the secret manually (do not commit real values to git):

```bash
kubectl -n roundcube create secret generic ai-inbox \
  --from-literal=IMAP_USER="$USER" \
  --from-literal=IMAP_PASSWORD="$PW" \
  --from-literal=LLM_API_KEY="$LLM_APIKEY"
```

DB credentials are sourced from the existing `roundcube-mysql-secret`.

For several users, create one Deployment (and ConfigMap/Secret) per mailbox.

### 5. Enable the Roundcube plugin

Add `ai_inbox` to your `ROUNDCUBEMAIL_PLUGINS` env var:

```
ROUNDCUBEMAIL_PLUGINS=archive,zipdownload,password,ai_inbox
```

## Database tables

- `ai_inbox_emails` — tracks which emails have been processed (unique per `user_id, uid, folder`)
- `ai_inbox_items` — the action items (title, description, due_date, due_bucket, status, source_uid, source_folder, source_subject, user_id)
- `ai_inbox_runs` — run history for debugging (per `user_id`)

Tables are created automatically on first run; existing tables are migrated in place (idempotently) on startup.

The plugin (separate repo) reads `due_bucket`, so the worker keeps it
correct: it is computed in code from `due_date` relative to today in
`TIMEZONE` (overdue/today → `today`, tomorrow → `tomorrow`, up to 7 days
→ `this_week`, otherwise `other`) and refreshed every cycle without
touching `updated_at`.

Items that predate `due_date` have `due_date = NULL` and keep whatever
bucket they already had — the worker never invents a date for them, and
the bucket refresh only touches items that have a real `due_date`. (New
items created without a date get bucket `other` at creation time, so
leaving undated rows alone is correct for both cases; a later LLM update
that provides a `due_date` — or explicitly clears it with `null` — takes
over the bucket from that point.)

## Upgrading

Existing installs have rows with no owner (`user_id IS NULL`), which the
plugin's default per-user mode never shows. Upgrade in this order:

1. **Leave the plugin in single-user mode** (`ai_inbox_single_user` set),
   so existing NULL-owner rows remain visible during the upgrade.
2. **Upgrade the worker.** On startup it migrates the schema (adds
   `user_id`/`due_date`, swaps the `ai_inbox_emails` unique key to
   `(user_id, uid, folder)`, adds indexes) and from then on writes every
   row with its resolved `user_id`. If — and only if — this worker's
   mailbox was the only one that ever wrote to these tables, you may set
   `BACKFILL_NULL_USER_ROWS=true` for the first cycles so the pre-existing
   NULL-owner rows in all three tables are assigned to this worker's
   user. **Do not enable this if another mailbox/user's worker ever wrote
   to the same tables**: it would hand their rows to this user. (It is
   idempotent; turn it back off once backfilled.)
3. **Check that `user_id` is filled in**, e.g.
   `SELECT user_id, COUNT(*) FROM ai_inbox_items GROUP BY user_id;`
   (and similarly for `ai_inbox_runs` / `ai_inbox_emails`). There should
   be no `NULL` group you care about.
4. **Set the plugin's `ai_inbox_single_user` to `null`** so it switches to
   per-user mode (`user_id = <logged-in user>`).

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q        # or: make test
```

IMAP and the LLM are faked. The database tests run against a real
MariaDB: locally, point them at one with `TEST_DB_HOST`, `TEST_DB_PORT`,
`TEST_DB_USER`, `TEST_DB_PASSWORD`, `TEST_DB_NAME` (a database named
`roundcube_ai_inbox_test` is created if needed; the tests drop/recreate
the `ai_inbox_*` and `users` tables in it). Without a reachable MariaDB
the DB tests are **skipped** (say so in your change description if that
happens). GitHub Actions (`.github/workflows/ci.yml`) runs the full suite
against a MariaDB service container and also builds the Docker image to
verify `zoneinfo`/`TIMEZONE` works in `python:3.12-slim` (via the
`tzdata` pip package).
