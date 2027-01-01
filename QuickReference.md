# Quick Reference — Nextcloud MCP Server

> Committed project quickstart notes. Contains NO secrets. Never paste API
> keys, tokens, or passwords here; use `$API_KEY`/env vars.

## Durable Facts
| Item | Value |
|------|-------|
| MCP port | `MCP_SERVER_PORT` (e.g. `6123`) |
| Internal base URL | `NEXTCLOUD_BASE_URL` (e.g. `http://mcpdev-nextcloud-<task>-web:80`) |
| Public URL | `NEXTCLOUD_PUBLIC_URL` (e.g. `http://nextcloud-public.local`; defaults to `NEXTCLOUD_BASE_URL`) |
| Auth scheme | Inbound `Authorization: Bearer <token>` where token is base64(`user:password`/app-password); forwarded to Nextcloud as HTTP Basic Auth |
| API quirks | Nextcloud 35 + apps calendar/contacts/notes/deck/mail/spreed/tables/collectives; Mail 6 stores drafts locally until moved to IMAP; calendars and Deck boards are soft-deleted (remain listed as deleted/403); calendar creation is rate-limited to 10/hour/user by default; collaboration collections have no delete endpoint; 1:1 Talk rooms cannot be deleted; out-of-office dates and share expiry are date-only (`YYYY-MM-DD`); `include_all_fields` is gated on aggregate lists by `ALLOW_ALL_AGGREGATE`; emitted URLs are rewritten from the internal origin to `NEXTCLOUD_PUBLIC_URL` |
| Key API paths | OCS `/ocs/v2.php/...`, DAV `/remote.php/dav/...`, app APIs `/index.php/apps/{notes,deck,mail}/api/...`, `/ocs/v2.php/apps/{spreed,tables,collectives,circles}/...` |
| Smoke / audit commands | see below |

## Disposable Dev Stack (dind — §3M)
```bash
export DOCKER_HOST="${DOCKER_HOST:?point at the dind daemon}"
TASK_ID="<short-id>"
OWNER="<agent-name>"
NET="mcpdev-nextcloud-${TASK_ID}"
DB_CONTAINER="mcpdev-nextcloud-${TASK_ID}-db"
REDIS_CONTAINER="mcpdev-nextcloud-${TASK_ID}-redis"
MAIL_CONTAINER="mcpdev-nextcloud-${TASK_ID}-mail"
WEB_CONTAINER="mcpdev-nextcloud-${TASK_ID}-web"
MCP_CONTAINER="mcpdev-nextcloud-${TASK_ID}-mcp"
MCP_PORT="6123"
NEXTCLOUD_BASE_URL="http://${WEB_CONTAINER}:80"
NEXTCLOUD_PUBLIC_URL="http://nextcloud-public.local"
# Agent shells may deny /tmp writes; set MCPDEV_SANDBOX_DIR to /repos/.mcpdev/${TASK_ID} if needed.
SB="${MCPDEV_SANDBOX_DIR:-/tmp/mcpdev/${TASK_ID}}"
mkdir -p "$SB" && chmod 700 "$SB"
umask 077

# Backend images (verified 2027-01-01; pin tags/digests as needed):
#   nextcloud:apache (35.0.4)            sha256:8c1f902eaa3790823facb734357a6697d606ef483a19a9db2b4999635085cfe1
#   mariadb:11                           sha256:2b25eed044d8a905fc485627cd479a424b44561ae5f5a39b63cc3e89edbb20d8
#   redis:7-alpine                       sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe
#   greenmail/standalone:latest (2.1.19)  sha256:9828726bf37261e8db743800b618ec3838717ba449ed8fcea19f4f4edd47e1c1
#   curlimages/curl:8.11.0               sha256:83a505ba2ba62f208ed6e410c268b7b9aa48f0f7b403c8108b9773b44199dbba
DB_PASSWORD="$(openssl rand -hex 16)"
ADMIN_USER="devadmin"
ADMIN_PASSWORD="$(openssl rand -hex 12)"
MAIL_USER="devadmin@local.test"
MAIL_PASSWORD="$(openssl rand -hex 12)"
SECOND_USER="devuser"
SECOND_PASSWORD="$(openssl rand -hex 12)"
cat > "$SB/sandbox.env" <<EOF
export DOCKER_HOST="tcp://paperclip-docker:2375"
export TASK_ID="${TASK_ID}"
export OWNER="${OWNER}"
export NET="${NET}"
export DB_CONTAINER="${DB_CONTAINER}"
export REDIS_CONTAINER="${REDIS_CONTAINER}"
export MAIL_CONTAINER="${MAIL_CONTAINER}"
export WEB_CONTAINER="${WEB_CONTAINER}"
export MCP_CONTAINER="${MCP_CONTAINER}"
export MCP_PORT="${MCP_PORT}"
export SB="${SB}"
export DB_PASSWORD="${DB_PASSWORD}"
export ADMIN_USER="${ADMIN_USER}"
export ADMIN_PASSWORD="${ADMIN_PASSWORD}"
export MAIL_USER="${MAIL_USER}"
export MAIL_PASSWORD="${MAIL_PASSWORD}"
export SECOND_USER="${SECOND_USER}"
export SECOND_PASSWORD="${SECOND_PASSWORD}"
export NEXTCLOUD_BASE_URL="http://${WEB_CONTAINER}:80"
export NEXTCLOUD_PUBLIC_URL="http://nextcloud-public.local"
EOF
chmod 600 "$SB/sandbox.env"
source "$SB/sandbox.env"

docker network create --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" "$NET"
docker volume create --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" "mcpdev-nextcloud-${TASK_ID}-db" >/dev/null
docker volume create --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" "mcpdev-nextcloud-${TASK_ID}-data" >/dev/null

# MariaDB + Redis + GreenMail (IMAP 3143 / SMTP 3025)
docker run -d --name "$DB_CONTAINER" --network "$NET" \
  --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" \
  -e MARIADB_ROOT_PASSWORD="$DB_PASSWORD" -e MARIADB_DATABASE=nextcloud \
  -e MARIADB_USER=nextcloud -e MARIADB_PASSWORD="$DB_PASSWORD" \
  -v "mcpdev-nextcloud-${TASK_ID}-db:/var/lib/mysql" mariadb:11
for i in $(seq 1 40); do
  docker exec "$DB_CONTAINER" mariadb-admin ping -uroot -p"$DB_PASSWORD" --silent >/dev/null 2>&1 && break
  sleep 1
done
docker run -d --name "$REDIS_CONTAINER" --network "$NET" \
  --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" redis:7-alpine
docker run -d --name "$MAIL_CONTAINER" --network "$NET" \
  --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" \
  -e GREENMAIL_OPTS="-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.users=${MAIL_USER}:${MAIL_PASSWORD}" \
  greenmail/standalone:latest
sleep 2

# Nextcloud web (auto-installs on first start; ~20-60s)
docker run -d --name "$WEB_CONTAINER" --network "$NET" \
  --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" \
  -e MYSQL_HOST="$DB_CONTAINER" -e MYSQL_DATABASE=nextcloud \
  -e MYSQL_USER=nextcloud -e MYSQL_PASSWORD="$DB_PASSWORD" \
  -e REDIS_HOST="$REDIS_CONTAINER" \
  -e NEXTCLOUD_ADMIN_USER="$ADMIN_USER" -e NEXTCLOUD_ADMIN_PASSWORD="$ADMIN_PASSWORD" \
  -e NEXTCLOUD_TRUSTED_DOMAINS="$WEB_CONTAINER localhost" \
  -e OVERWRITEPROTOCOL=http -e OVERWRITECLIURL="http://${WEB_CONTAINER}" \
  -v "mcpdev-nextcloud-${TASK_ID}-data:/var/www/html" nextcloud:apache
# Wait for the entrypoint's first-run install to finish (do NOT run occ as root
# while files are still being initialized; it can create root-owned config.php).
for i in $(seq 1 180); do
  docker logs "$WEB_CONTAINER" 2>&1 | grep -q "Initializing finished" && break
  sleep 1
done
docker exec -u www-data "$WEB_CONTAINER" php /var/www/html/occ status | grep -q 'installed: true'

# Apps required by the MCP tools (network access to the Nextcloud app store)
for app in calendar contacts notes deck mail spreed tables collectives; do
  docker exec -u www-data "$WEB_CONTAINER" php /var/www/html/occ app:install "$app"
done
# Disposable-stack only: allow repeated test/audit runs beyond the default 10/hour calendar limit.
docker exec -u www-data "$WEB_CONTAINER" php /var/www/html/occ config:app:set dav rateLimitCalendarCreation --value=100
```

## Build & Run MCP Server (task network)
```bash
# Build once (first build ~55-70s; cached rebuild <2s)
docker build --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" \
  -t "nextcloud-mcp:${TASK_ID}" /repos/nextcloud-mcp

# Mail: create IMAP folders BEFORE creating the Mail account, then create + sync it.
docker run --rm -i --network "$NET" --entrypoint python \
  -e MAIL_CONTAINER="$MAIL_CONTAINER" -e MAIL_USER="$MAIL_USER" -e MAIL_PASSWORD="$MAIL_PASSWORD" \
  "nextcloud-mcp:${TASK_ID}" - <<'PY'
import imaplib, os
m = imaplib.IMAP4(os.environ["MAIL_CONTAINER"], 3143)
m.login(os.environ["MAIL_USER"], os.environ["MAIL_PASSWORD"])
for box in ("Drafts", "Sent", "Trash", "Archive", "Junk"):
    m.create(box)
m.logout()
PY
docker exec -u www-data "$WEB_CONTAINER" php /var/www/html/occ mail:account:create-imap \
  "${ADMIN_USER}" "Dev Mail" "${MAIL_USER}" "${MAIL_CONTAINER}" 3143 none \
  "${MAIL_USER}" "${MAIL_PASSWORD}" "${MAIL_CONTAINER}" 3025 none \
  "${MAIL_USER}" "${MAIL_PASSWORD}" password
docker exec -u www-data "$WEB_CONTAINER" php /var/www/html/occ mail:account:sync 1
# Second user for test_runner DM/Talk/Circle peer operations
docker exec -u www-data -e OC_PASS="${SECOND_PASSWORD}" "$WEB_CONTAINER" \
  php /var/www/html/occ user:add --password-from-env --display-name "Dev User" "${SECOND_USER}"

# Mint the dev API key (base64 user:password) into the mode-600 env file only.
export API_KEY="$(printf '%s:%s' "$ADMIN_USER" "$ADMIN_PASSWORD" | base64 -w0)"
cat >> "$SB/sandbox.env" <<EOF
export API_KEY="${API_KEY}"
EOF
chmod 600 "$SB/sandbox.env"

docker rm -f "$MCP_CONTAINER" 2>/dev/null || true
docker run -d --name "$MCP_CONTAINER" --network "$NET" \
  --label "mcpdev.task=${TASK_ID}" --label "mcpdev.owner=${OWNER}" \
  -e NEXTCLOUD_BASE_URL="$NEXTCLOUD_BASE_URL" \
  -e NEXTCLOUD_PUBLIC_URL="$NEXTCLOUD_PUBLIC_URL" \
  -e MCP_SERVER_PORT="$MCP_PORT" \
  "nextcloud-mcp:${TASK_ID}"
sleep 3
docker logs --tail 10 "$MCP_CONTAINER"
```

## Run Tests and Semantic Audit
```bash
docker exec "$MCP_CONTAINER" \
  env API_KEY="$API_KEY" MCP_URL="http://${MCP_CONTAINER}:${MCP_PORT}/mcp" \
  python -m src.test_runner

docker exec "$MCP_CONTAINER" \
  env API_KEY="$API_KEY" MCP_URL="http://${MCP_CONTAINER}:${MCP_PORT}/mcp" \
      NEXTCLOUD_BASE_URL="$NEXTCLOUD_BASE_URL" \
      NEXTCLOUD_PUBLIC_URL="$NEXTCLOUD_PUBLIC_URL" \
  python -m src.audit.runner --all \
      --report /tmp/nextcloud-audit.md --json /tmp/nextcloud-audit.json

docker exec "$MCP_CONTAINER" env MCP_URL="http://${MCP_CONTAINER}:${MCP_PORT}/mcp" \
  python -m src.audit.runner --l0 --quiet
docker exec "$MCP_CONTAINER" python -m src.audit.selftest

# Explicit public-URL fallback check: recreate the MCP container without
# NEXTCLOUD_PUBLIC_URL and run the urls domain against NEXTCLOUD_BASE_URL.
# ALLOW_ALL_AGGREGATE=true check: recreate with -e ALLOW_ALL_AGGREGATE=true and
# pass ALLOW_ALL_AGGREGATE=true to the audit for the projection+schema domains.
```

## Teardown
```bash
docker ps -aq --filter "label=mcpdev.task=${TASK_ID}" | xargs -r docker rm -f
docker network rm "$NET" 2>/dev/null || true
docker volume ls -q --filter "label=mcpdev.task=${TASK_ID}" | xargs -r docker volume rm 2>/dev/null || true
docker images -q --filter "label=mcpdev.task=${TASK_ID}" | xargs -r docker rmi 2>/dev/null || true
rm -f "$SB/sandbox.env"

# Verification: all four commands must print nothing
docker ps -a --filter "label=mcpdev.task=${TASK_ID}" --format '{{.Names}}'
docker network ls --filter "label=mcpdev.task=${TASK_ID}" --format '{{.Name}}'
docker volume ls --filter "label=mcpdev.task=${TASK_ID}" --format '{{.Name}}'
docker images --filter "label=mcpdev.task=${TASK_ID}" --format '{{.Repository}}:{{.Tag}}'
```

## Files
- `src/main.py` — Tool definitions, Pydantic input models, MCP entrypoint
- `src/client.py` — Nextcloud API/DAV client, projection, date conversion, public URL rewriting
- `src/test_runner.py` — Smoke test harness
- `src/audit/` — Semantic audit suite (`python -m src.audit.runner`)
- `QuickReference.md` — this committed secret-free quickstart
