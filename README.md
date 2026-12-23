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
2. Chooses the timezone that defines "today" (see "Timezone" below)
3. Claims pre-existing NULL-owner rows when that's provably safe (automatic backfill, see "Upgrading") — before reading processed UIDs, so claimed emails aren't processed again
4. Once a day, prunes aged-out rows (retention, see "Database tables")
5. Recalculates `due_bucket` from stored `due_date`s (so "today"/"tomorrow" never go stale)
6. Fetches the oldest not-yet-processed emails above the newest processed UID — new arrivals (a backlog drains over several runs), searching in ascending UID windows so folders with hundreds of thousands of messages stay within IMAP response limits
7. Sends new emails + this user's current items to the LLM
8. LLM returns JSON actions (add/update/cancel/complete) with `due_date`s; the worker computes `due_bucket`s in code
9. Applies the actions **and** records the emails as processed in a single database transaction — if the LLM or applying actions fails, nothing is recorded and the same emails are retried next cycle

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

One wrinkle: Roundcube stores `users.username` as the login name resolved
at first login — often the full email address even when your IMAP login is
the bare local part (e.g. `alice` vs `alice@mail.example.com`). When the
exact configured username matches nothing, the worker therefore also tries
the other form (bare → `alice@%`, full address → bare local part) and uses
it only if exactly one row matches; the inferred username is logged. If
several rows match, it logs the candidates — set `ROUNDCUBE_USER` to the
full stored username and/or `ROUNDCUBE_MAIL_HOST` to disambiguate.

## Timezone

"Today" — used for due buckets and in the LLM prompt — is defined by a
timezone chosen each cycle, in this order:

1. The `TIMEZONE` env var, if set. An invalid value is a configuration
   error and fails the run.
2. The user's `ai_inbox_timezone` preference. The plugin saves the
   timezone each user picks in Roundcube settings there.
3. Roundcube's own `timezone` preference for the user, unless it is `auto`.
4. `UTC`.

Corrupt preferences, or an unknown timezone in a preference, fall through
to the next option and never fail the cycle. The chosen timezone (and
where it came from) is logged whenever it changes. Normally you don't set
`TIMEZONE` at all; set it only to override every user's preference.

## Setup

### 1. Build the image

```bash
make build
```

The build stamps the current git commit into the image; the worker logs
it at startup (`Build: <short-hash>`), so you can tell which version a
running pod/container is. With plain `docker build`/`docker compose
build`, pass it explicitly:
`--build-arg BUILD_COMMIT=$(git rev-parse HEAD)`. A runtime
`BUILD_COMMIT` env var overrides the baked value (e.g. for
registry-built images); source runs fall back to `git rev-parse` in the
checkout, else `unknown`.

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
| `BUILD_COMMIT` | *(baked at build)* | Build identification logged at startup (`Build: <short-hash>`). Normally set from the git SHA at image build time (see "Build the image"); a runtime value overrides it |
| `ROUNDCUBE_USER` | `IMAP_USER` | Username matched against `users.username` to resolve this worker's `user_id`. Set only if it differs from the IMAP login. If the exact name matches nothing, a bare local part (e.g. `alice`) is matched against `alice@<domain>` rows and a full address against the bare local part — but only when exactly one such row exists |
| `ROUNDCUBE_MAIL_HOST` | *(unset)* | Optional: also match `users.mail_host`. Only needed if a username is ambiguous |
| `ROUNDCUBE_DB_PREFIX` | *(empty)* | Optional prefix for the Roundcube `users` table only (e.g. `rc_`). The `ai_inbox_*` tables are always unprefixed |
| `BACKFILL_NULL_USER_ROWS` | `auto` | How to handle pre-existing `user_id IS NULL` rows. `auto` (default): claim them only when provably this mailbox's (single Roundcube user, or stored emails match this mailbox's headers) — see "Upgrading". `true`: always assign them to this worker's user. `false`: never |
| `TIMEZONE` | *(unset)* | Optional explicit IANA timezone defining "today" for due dates/buckets, e.g. `America/Chicago`. When unset, the timezone comes from the user's Roundcube preferences, then `UTC`. See "Timezone" |
| `LOOKBACK_DAYS` | `7` | First-run baseline window: on a user's first run only mail newer than this is imported. After that, only mail newer than the newest processed UID is fetched — new arrivals regardless of age, so a backlog that ages past this window during an outage is not stranded; older unprocessed holes below that watermark are left alone (the worker is not a history importer) |
| `RUNS_RETENTION_DAYS` | `90` | Daily pruning: delete this user's run-history rows older than N days. `0` = keep forever |
| `ITEMS_RETENTION_DAYS` | `365` | Daily pruning: delete this user's completed/cancelled items older than N days (active items are never pruned). `0` = keep forever |
| `EMAILS_RETENTION_DAYS` | `365` | Daily pruning: delete this user's processed-email records older than N days, keeping each folder's newest-UID watermark row. `0` = keep forever |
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

**Retention:** once a day the worker prunes aged-out rows belonging to its
user (see the `*_RETENTION_DAYS` env vars): run history older than 90
days, completed/cancelled items older than 365 days (active items are
never pruned), and processed-email records older than 365 days — except
each folder's newest-UID row, which anchors the fetch watermark. Set a
variable to `0` to disable pruning for that table. Unclaimed NULL-owner
rows are never pruned.

The plugin (separate repo) reads `due_bucket`, so the worker keeps it
correct: it is computed in code from `due_date` relative to today in the
chosen timezone (see "Timezone"; overdue/today → `today`, tomorrow →
`tomorrow`, up to 7 days → `this_week`, otherwise `other`) and refreshed
every cycle without touching `updated_at`.

Items that predate `due_date` have `due_date = NULL` and keep whatever
bucket they already had — the worker never invents a date for them, and
the bucket refresh only touches items that have a real `due_date`. (New
items created without a date get bucket `other` at creation time, so
leaving undated rows alone is correct for both cases; a later LLM update
that provides a `due_date` — or explicitly clears it with `null` — takes
over the bucket from that point.)

## Upgrading

Existing installs have rows with no owner (`user_id IS NULL`), which the
plugin's default per-user mode never shows. In the normal case **no
settings are needed** — upgrade the worker first, then the plugin:

1. **Upgrade the worker.** On startup it migrates the schema (adds
   `user_id`/`due_date`, swaps the `ai_inbox_emails` unique key to
   `(user_id, uid, folder)`, adds indexes) and from then on writes every
   row with its resolved `user_id`. It also reads each user's timezone
   from Roundcube preferences (`ai_inbox_timezone`, saved by the plugin),
   so no `TIMEZONE` env var is needed.
2. **Automatic backfill claims the NULL-owner rows.** If such rows exist,
   the worker assigns them to its user when that's provably safe: either
   Roundcube's `users` table has exactly one user, or the NULL-owner
   emails stored for `IMAP_FOLDER` match this mailbox (subject and sender
   of the stored UIDs, fetched header-only). At least one email must
   match and none may mismatch; UIDs deleted from the mailbox and rows
   with both subject and sender empty count as neither, and NULL-owner
   emails stored for any other folder block claiming entirely. If the
   worker decides not to claim, it logs once why, and how to override.
   To force claiming anyway (you know the rows are yours, but e.g. mail
   moved folders) set `BACKFILL_NULL_USER_ROWS=true`; to never claim, set
   it to `false`. The default is `auto`. If the IMAP check itself fails,
   the run fails and is retried next cycle rather than processing mail
   without the claim. Claiming is a single transaction; once no
   NULL-owner rows remain it costs one cheap query per cycle.
3. **Upgrade the plugin** (now that `user_id` is filled in) to get the
   per-user timezone setting. If you previously set the plugin's
   `ai_inbox_single_user` for the old upgrade path, clear it so the
   plugin uses per-user mode (`user_id = <logged-in user>`).

Check that `user_id` is filled in, e.g.
`SELECT user_id, COUNT(*) FROM ai_inbox_items GROUP BY user_id;`
(and similarly for `ai_inbox_runs` / `ai_inbox_emails`). There should be
no `NULL` group once backfill has run.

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
against a MariaDB service container and also builds the Docker image
(stamped with the build commit) to verify `zoneinfo`/`TIMEZONE` works in
`python:3.12-slim` (via the `tzdata` pip package).
