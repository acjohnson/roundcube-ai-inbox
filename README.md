# AI Inbox Worker

Background worker that reads emails via IMAP, sends them to a local LLM, and maintains a reconciled list of action items in MariaDB.

## Architecture

```
IMAP ──► Python Worker ──► LLM (llama.cpp)
              │
              ▼
         MariaDB ◄── Roundcube Plugin (reads items for display)
```

The worker runs in a loop (default: every 15 minutes):
1. Fetches new emails since last run
2. Sends new emails + current item state to the LLM
3. LLM returns JSON actions (add/update/cancel/complete)
4. Actions are applied to the `ai_inbox_items` table

## Setup

### 1. Build the image

```bash
make build
```

### 2. Add to your docker-compose

Merge the `ai-inbox` service from `docker-compose.yml` into your existing compose file.

### 3. Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `IMAP_HOST` | `localhost` | IMAP server host |
| `IMAP_PORT` | `993` | IMAP port |
| `IMAP_USER` | — | IMAP username |
| `IMAP_PASSWORD` | — | IMAP password |
| `IMAP_FOLDER` | `INBOX` | Folder to monitor |
| `LLM_API_URL` | `https://llm.example.com/qwen/v1` | LLM endpoint |
| `LLM_API_KEY` | — | Bearer token |
| `LLM_MODEL` | `qwen` | Model name |
| `DB_HOST` | `mysql` | MariaDB host |
| `DB_PORT` | `3306` | MariaDB port |
| `DB_NAME` | `roundcubemail` | Database name |
| `DB_USER` | `roundcube` | DB user |
| `DB_PASSWORD` | — | DB password |
| `LOOKBACK_DAYS` | `7` | How far back to fetch emails |
| `POLL_INTERVAL` | `900` | Seconds between runs |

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

### 5. Enable the Roundcube plugin

Add `ai_inbox` to your `ROUNDCUBEMAIL_PLUGINS` env var:

```
ROUNDCUBEMAIL_PLUGINS=archive,zipdownload,password,ai_inbox
```

## Database tables

- `ai_inbox_emails` — tracks which emails have been processed
- `ai_inbox_items` — the action items (title, description, due_bucket, status)
- `ai_inbox_runs` — run history for debugging

Tables are created automatically on first run.
