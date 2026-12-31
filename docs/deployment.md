# Basement PC deployment

This runbook deploys to the Linux basement PC with Docker Engine and the Compose plugin. Docker publishes the application on Linux loopback. `tailscale serve` terminates HTTPS for the tailnet hostname; when the public tunnel is configured, its connector also reaches the app through the loopback-published port. PostgreSQL is not published to the host or network.

## Storage and network boundaries

| Item | Location | Retention or exposure |
|---|---|---|
| Application source and synthetic fixture | Git checkout | Code only; never add populated environment files, CSV exports, database files, or dumps. |
| Secrets and per-machine settings | A protected file outside the checkout, such as `/path/to/financial-planner-config/production.env` | Keep until rotated; restrict its permissions to the operator account. |
| PostgreSQL data | Docker named volume selected by `POSTGRES_VOLUME_NAME` | Durable across container replacement; never commit or manually edit it. |
| Receipt files | Docker named volume selected by `RECEIPTS_VOLUME_NAME` (`RECEIPTS_DIR=/receipts`) | Durable across container replacement. Served only through access-checked views, never as static or media files. Deleting a receipt drops the database row immediately; the file is removed within about two days. Nightly backups archive this directory next to the database dump and keep deleted receipts' files until those copies rotate out. |
| Logical backups | `BACKUP_DIR` on the second local disk | Keep the 14 newest nightly dumps and 8 newest Sunday weekly copies. |
| Operator audit journal | `BACKUP_DIR/audit/application` and `BACKUP_DIR/audit/maintenance` (bind-mounted at `/operator-audit`) | Metadata-only JSONL shards kept 90 days. Compose creates the directories if missing; restrict them to the operator. See [the audit trail](audit-trail.md#deploying-and-reading-the-journal). |
| Source CSV exports | A private folder outside the checkout | The application discards an uploaded source after a successful import; the operator should remove the original export when no longer needed. |
| Staged CSV uploads | A tmpfs (memory-backed) mount at `/run/csv-staging` inside the app container | Never written to disk. Each upload expires within an hour, is deleted on cancel, and is discarded whenever the container stops or restarts. |
| Web listener | `127.0.0.1:APP_PORT` on the basement PC | No direct LAN listener. Tailscale Serve exposes HTTPS inside the tailnet; the configured public tunnel exposes the public hostname. |

Django still requires a valid signed-in session after a request reaches the app. Tailscale limits the tailnet route, and the public tunnel provides the public route; neither replaces application authentication or private/household authorization. Do not use Tailscale Funnel, a router port-forward, or a `0.0.0.0` host port.

## First deployment

Prerequisites are Docker Engine with the Compose plugin, Tailscale connected to the intended tailnet, Git, Bash, host Python 3.10+ (stdlib only for the post-deploy check), curl, and a mounted second local disk for backups. Enable the Docker and Tailscale services at boot using the host's service manager; on a systemd host the owner checks `systemctl is-enabled docker tailscaled` and `systemctl is-active docker tailscaled`. Containers with `restart: unless-stopped` resume when the daemon starts unless explicitly stopped.

Run the Bash commands from the deployed checkout, for example `/path/to/financial-planner`. Every `/path/to/...` below is a placeholder: substitute the host's protected paths, and keep populated configuration and backup data outside the checkout. Do not source the env file in your shell; Compose reads it.

1. Create protected configuration and backup directories outside the checkout:

   ```bash
   umask 077
   Config='/path/to/financial-planner-config/production.env'
   BackupDir='/path/to/financial-planner-backups'
   install -d -m 700 "$(dirname "$Config")" "$BackupDir"
   cp .env.example "$Config"
   chmod 600 "$Config"
   ```

2. Edit `/path/to/financial-planner-config/production.env`. Replace both example secrets and both host placeholders. Keep the tailnet MagicDNS name first and the public hostname second in `DJANGO_ALLOWED_HOSTS`; list their matching HTTPS origins in the same order in `DJANGO_CSRF_TRUSTED_ORIGINS`. The first allowed host remains the passkey relying-party ID. Set `BACKUP_DIR=/path/to/financial-planner-backups`. Generate the Django secret and database password independently. Generate each with host Python:

   ```dotenv
   DJANGO_ALLOWED_HOSTS=<tailnet-host>,<public-host>
   DJANGO_CSRF_TRUSTED_ORIGINS=https://<tailnet-host>,https://<public-host>
   ```

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

   Do not reuse the example values. Keep `DJANGO_SECURE_COOKIES` and redirect behavior at their production defaults in `compose.yml`. Leave `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` empty until you finish the Google Cloud Console steps below; password-only sign-in works without them.

   Set `FIELD_ENCRYPTION_KEY` to a Fernet key. Losing it means every member must reconnect SimpleFIN; backups keep only ciphertext. Generate one:

   ```bash
   python3 -c "import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
   ```

   `AUDIT_RETENTION_DAYS` (default 90) and `AUDIT_PURGE_BATCH_SIZE` (default 1000) control how long the in-app audit trail is kept; see [the audit trail](audit-trail.md).

   `SIMPLEFIN_SYNC_CRON` defaults to `30 6 * * *` (06:30 in `TZ`). It uses the same five-field cron shape as `BACKUP_CRON`, with numbers only: write `1-5` for Monday to Friday, not `MON-FRI`, and `1` for January, not `JAN`. Each field accepts `*`, a number, a range `a-b`, a step `/n` with `n` of at least 1, and comma lists, with every value in range (minute 0–59, hour 0–23, day 1–31, month 1–12, weekday 0–7 where 0 and 7 are Sunday). If the schedule breaks these rules or never matches a time in the next year (for example `30 6 31 2 *`), the one-shot `config-check` service refuses it and `background` is not started. `config-check` runs `background`'s startup validation with `background`'s own image and environment, then exits. It has no build of its own, so every `build` of `background` below also updates it. Only `background` depends on it, so `docker compose up -d` exits non-zero with `service "config-check" didn't complete successfully`, `background` stays created but never runs (no restart loop, `RestartCount` 0), and `app` and `backup` keep running. `docker compose logs config-check` shows the message naming the problem, for example `ValueError: SIMPLEFIN_SYNC_CRON has a minute outside 0-59`, and `/health/` stays 200 with a second line, `background not started: <the same message> (docker compose logs config-check)`. Fix the value and run `up -d` again. The post-deploy check reports `background` as not running. Optional `OPERATOR_USERNAMES` names who receive backup health alerts. Optional `OFFSITE_RCLONE_REMOTE` and `OFFSITE_AGE_RECIPIENT` enable the encrypted off-site copy; see Backups below.

3. Validate, build, migrate, and start the stack:

   ```bash
   Config='/path/to/financial-planner-config/production.env'
   export GIT_SHA="$(git rev-parse HEAD)"
   docker compose --env-file "$Config" config --quiet
   docker compose --env-file "$Config" up -d --build
   docker compose --env-file "$Config" ps
   ```

   `GIT_SHA` records the checked-out commit in each image, and `/health/` reports it (see [production signals](production-signals.md)). Without it the images say `unknown` and the post-deploy check fails.

   The app entrypoint runs `python manage.py migrate --noinput` before Gunicorn starts. Both the application and PostgreSQL should report `healthy`; the `backup` and `background` services should report `Up`, and `config-check` should have exited with code 0.

4. Configure persistent tailnet-only HTTPS using the current Tailscale CLI syntax:

   ```bash
   tailscale serve --bg http://127.0.0.1:8000
   tailscale serve status
   ```

   If `APP_PORT` is not 8000, use its value in the target URL. Tailscale Serve accepts only loopback HTTP proxy targets and supplies `X-Forwarded-Proto` and `X-Forwarded-For`. Django trusts that proxy header, redirects other HTTP requests to HTTPS, and uses secure session and CSRF cookies. Inside the container, Serve's connections to the loopback-published port arrive from the compose network's gateway, so compose sets `TRUSTED_PROXY_IPS=default-gateway` for the app service and the app reads that address from its route table at start-up. Sign-in and session logs, and the sign-in throttle, then use the right-most `X-Forwarded-For` address (the hop Serve added), or `CF-Connecting-IP` when a request carries it (see Production mode and break-glass below). A connection from any other address, such as another container connecting directly to `app:8000`, has its `X-Forwarded-For` ignored. Anything else on the host that reaches the published port also arrives from the gateway, and so does a container that goes through `host.docker.internal` to that port (the `app` and `background` services map it to the host gateway), so the per-username sign-in limit in [authentication](authentication.md) still bounds password guessing from there. Override `TRUSTED_PROXY_IPS` in the env file only for a different proxy layout; set it to an empty value to ignore `X-Forwarded-For` entirely. Open the HTTPS MagicDNS URL shown by `tailscale serve status`. Serve remains tailnet-only; the separate public tunnel uses its configured public hostname. See the [Tailscale Serve command reference](https://tailscale.com/docs/reference/tailscale-cli/serve).

   **When the PC already runs other services**, check before choosing ports:

   - Run `ss -ltn` and pick an unused loopback `APP_PORT`. Another container, such as Portainer, often holds 8000.
   - Run `tailscale serve status` first. The command above maps the default HTTPS port (443). If 443 already proxies another app, running it replaces that mapping. Add the app on its own HTTPS port instead, one that is neither listed in `tailscale serve status` nor listening on the tailnet address:

     ```bash
     tailscale serve --bg --https=10443 http://127.0.0.1:8210
     ```

   - With a non-default HTTPS port, `DJANGO_CSRF_TRUSTED_ORIGINS` must include it, for example `https://<tailnet-host>:10443`, or every sign-in and form post fails the CSRF check. `DJANGO_ALLOWED_HOSTS` stays the bare MagicDNS name, without a port. Passkeys use that hostname as the WebAuthn relying party ID and the CSRF origins (including `:10443`) as the allowed origin list, so members must open the same HTTPS MagicDNS URL to register or use a passkey.
   - To remove only this app's route later, run `tailscale serve --https=10443 off`.

5. Create the first account. Set `SETUP_CODE` in the env file to a long random value. The same generator as in step 2 works. A running container does not reread the env file, so recreate the app if the stack is already up:

   ```bash
   docker compose --env-file "$Config" up -d --force-recreate app
   ```

   Then open `/setup/` on the HTTPS MagicDNS URL. Enter the code with a username, display name, household name, and password, read the privacy and data policy, and save the one-time recovery codes. Accepting the policy is optional at setup. They are shown only once. After the first member exists, `/setup/` returns 404. You can then remove `SETUP_CODE` from the env file. If you do, recreate the app the same way. When Google sign-in is configured, the page also offers **Set up with Google**; the setup code is still required before the redirect to Google.

   To use your own policy text, set `PRIVACY_POLICY_PATH` to a file (or a directory that contains `privacy-policy.md`) that is visible inside the app container, then publish:

   ```bash
   docker compose --env-file "$Config" exec app python manage.py publish_privacy_policy --material
   ```

   Omit `--material` for typo-fix versions that should not ask members to accept again. `/privacy-policy/` is public and shows the current version and date.

   The CLI still works if you prefer not to use the browser page:

   ```bash
   docker compose --env-file "$Config" exec app python manage.py seed_first_user --username USERNAME --display-name "DISPLAY NAME" --household "HOUSEHOLD NAME"
   ```

## Production mode and break-glass

Set `GOOGLE_ONLY_SIGN_IN=true` in `production.env` once Google sign-in works and every member has connected Google, then recreate the app container the same way as for `SETUP_CODE`. Google is then the only way in and no password is accepted anywhere; [authentication](authentication.md#production-mode-google-only-sign-in) lists what changes. The app refuses to start with the flag on while `GOOGLE_CLIENT_ID` or `GOOGLE_CLIENT_SECRET` is empty, and with any value other than `true` or `false`. To go back, set it to `false` and recreate the app; stored passwords and recovery codes work again.

When a member cannot sign in, run the break-glass command on the basement PC. It works with production mode on or off:

```bash
docker compose --env-file "$Config" exec app python manage.py break_glass_sign_in --username USERNAME
```

It prints a one-time path such as `/break-glass/<token>/`. Open it on the tailnet address (`https://<tailnet-host>/break-glass/<token>/`) within 15 minutes and press **Sign in**. Add `--unlink-google` when the member's Google account is lost or compromised, so they can connect another one on **Sign-in & security** after signing in. Running the command signs the member out on every device, and using the link does so again before it starts the new session. The link works once, a new link cancels the earlier one, and it is refused through the public tunnel: a request that carries `CF-Connecting-IP` gets 404. The tunnel should also block `/break-glass/` (#794). The printed path is a secret until used; do not paste it into an issue or a chat.

`TRUSTED_PROXY_IPS` must include the address the cloudflared connector connects from (#794 sets it up). From a listed address the app takes the visitor's address from `CF-Connecting-IP`, and without that header from the right-most `X-Forwarded-For` hop; from any other address it ignores both. When cloudflared runs on the host and reaches the loopback-published port, it arrives from the same compose gateway as Tailscale Serve, which the default `default-gateway` already lists.

## Google Cloud Console (optional sign-in)

Google sign-in stays off until both `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are set in `production.env`. Recreate the app container after changing them, the same way as for `SETUP_CODE`.

1. In [Google Cloud Console](https://console.cloud.google.com/), create or select a project. Open **APIs & Services** → **OAuth consent screen**. Choose **External** and **Testing**. Add the household members who will sign in as **Test users**. Do not publish the app for the first release; testing mode is enough for a household. Request only the `openid`, `email`, and `profile` scopes.
2. Open **APIs & Services** → **Credentials** → **Create credentials** → **OAuth client ID**. Application type is **Web application**.
3. Authorized JavaScript origins: add both `https://<public-host>` and `https://<tailnet-host>`. Include a non-default port in the origin when that hostname uses one.
4. Authorized redirect URIs: add both `https://<public-host>/accounts/google/login/callback/` and `https://<tailnet-host>/accounts/google/login/callback/`. Include each hostname's non-default port when used. The path is exact; a missing port or a trailing-path mismatch fails the Google handshake.
5. Copy the client id and secret into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. They are secrets; keep them in the protected env file, not in Git. Recreate the app container so it reads the new values.

## Health and operations

`GET /health/` is intentionally unauthenticated so Docker and an operator can monitor readiness. It performs `SELECT 1` and returns only `ok` with HTTP 200 or `unavailable` with HTTP 503; it never returns financial records, database names, credentials, or error details. Its `X-App-Revision` header is the short SHA the image was built from. [Production signals](production-signals.md) lists the read-only commands for every other signal: restarts, tracebacks, backup state and reconciliation.

```bash
curl --fail --silent --show-error https://BASEMENT-PC.MAGICDNS-NAME/health/
docker compose --env-file "$Config" ps
docker compose --env-file "$Config" logs --tail 50 app backup background db
```

The container health check (`python -m financial_planner.healthcheck`) probes the app on loopback using the first concrete entry of `DJANGO_ALLOWED_HOSTS` as its `Host` header, because Django rejects any host that is not allowed. Put the MagicDNS name first and do not start the list with `*`; otherwise the container can be reported unhealthy while the app works.

All four long-running containers use `restart: unless-stopped`. Confirm Docker and Tailscale start at boot, the backup disk is mounted before Compose starts, and the app is reachable through Serve after a host reboot; no interactive sign-in should be needed.

Application logs must not be used for transaction details or raw import rows. Stop the deployment with `docker compose --env-file "$Config" stop`; do not add `--volumes` when stopping or updating it.

A household member can only leave through the application. To end someone else's current membership from the basement PC, run:

```bash
docker compose --env-file "$Config" exec app python manage.py evict_household_member --username USERNAME
```

That applies the same shared-account exit rules as leaving. It prints a short confirmation and does not name accounts, transactions, or amounts. An unknown username, a person with no current membership, and a repeated eviction each fail with a clear message.

### Unfinished requests

The app's Gunicorn worker (`financial_planner/request_worker.py`) ends a request that does not arrive. `GUNICORN_TIMEOUT` (660 seconds) does not do that: it restarts a worker process that hangs.

| The client sends | The request ends, and with it the connection |
|---|---|
| A header of at most 32 KiB and a body of at most 16 KiB: every page, and most forms | 20 seconds after it opened, or after the first byte of a later request on it, if the request is not complete |
| A larger body: uploads and long texts. Also one whose size is not known in advance (chunked), which browsers do not send for a form | after 20 seconds without a new byte, or once the app has waited for 20 seconds plus one second for every 4 KiB received |
| A header of more than 32 KiB | at once, with status 431 |

- A request of the first kind takes no thread until it is complete. One of the second kind is read by a thread, and at most two of the four threads in each of the two worker processes do that at a time. The other threads never wait for a body to arrive.
- Normally only a member's upload gets one of those two threads. Before a request of the second kind gets in line, the app looks at its header for a moment, one request at a time. If the request comes from someone who is not signed in, the app answers without waiting for the body.
- When that look fails, for example because the database refuses a connection, the request gets in line whoever sends it, and the app decides again before it reads the body. The log then has the line `Could not find out by its header who sends a large request`, at most once a minute for each process. It names the kind of the error, but no address, path or cookie.
- A look can hang, for example with the database. When one takes more than 10 seconds, the next one may begin beside it, but it takes the place of an upload: at most two threads look, and looks and uploads together hold at most three of the four. When two hang, further uploads have to wait, but looks and uploads never take the last thread. Pages get it as long as nothing else holds it, such as the app's own work or large downloads that clients read slowly or not at all: how many of those may wait (see below) does not take looks that hang into account. For example, two looks that hang and two such downloads, or one look, two uploads and one download, hold all four threads. Then no page is answered in that process until one of them ends. With fewer than four threads no second look begins, so one that hangs holds up all uploads of its process until it is done. With `GUNICORN_THREADS=2` it holds up everything in that process together with one upload or one such download, with 1 it does so alone.
- An upload waits up to 60 seconds in all, for the look and for its turn, and is then closed without an answer, even if the other process has a free thread. A look that is running by then, or is next for a thread, is not given up: the upload is closed when it is done.
- The wait for a free thread for the look counts too. So an upload that finds none for that long, for example because the app itself is working in all of them, is closed as well, although nothing hangs and even if the client has sent all of it.
- A request of the second kind that is still in line for its look after those 60 seconds is closed without an answer whoever sends it, also someone who is not signed in. That can happen when a look hangs while two uploads are being read, because no second look begins then, or when two looks hang. It is meant to be that way: more looks could take the last thread.
- A request of the second kind whose body the app does not read to the end keeps its place among those two until its answer has been sent. That answer says `Connection: close`.
- A client that asks before it sends its body (`Expect: 100-continue`) is told to go on when its body is awaited: at once for a small one, and when an upload has its turn.
- A request that ends because its header did not become complete in time gets no answer, not even a 400.
- When the app stops, a request of the first kind that is still arriving has 2 more seconds.
- Only waiting for the client counts. The app may take as long as it needs to make its answer, such as 10 minutes for a chat answer.
- Once it has its turn, an upload that keeps coming at 4 KiB a second or more arrives. At that rate the largest one the app accepts (13 MiB) takes about 55 minutes.
- While slow uploads keep those threads busy, pages and small forms still work as long as one of the other threads is free, but another upload may fail. The app's own work, a look that hangs included, can hold both of them, or one while a slow large download holds the other.
- With `GUNICORN_THREADS=1` that one thread also reads uploads, so a slow upload holds up its whole process. With 2, a slow upload and a slow large download together do. Keep at least 3.

Unfinished requests get only a part of the connections of a process, so that others still get in. A process takes 960 connections with the usual 1,024 open files and four threads. A fifth of them, 192, is the most for each of these:

| Kind | When there is one more |
|---|---|
| Requests of the first kind that are still arriving | The one that began to arrive first ends without an answer. A request for a page usually arrives in one piece and is through before that. |
| Requests of the second kind whose header the app has not looked at | The new one ends without an answer, so that those in line keep their turn. |
| Uploads that wait for a thread | The new one ends without an answer, for the same reason. |
| Connections that have their answer and wait up to 2 seconds for the client to close, as after an upload the app did not read | The oldest is closed. |

- What a process keeps of all four kinds together takes at most about 35 MiB of its memory.
- An upload that a thread already reads never ends to make room. Once it has its turn, a slow but steady upload therefore still arrives.
- While very many requests are unfinished, a form that arrives slowly may end early, and an upload may find no place in line. Trying again later helps. Behind a proxy the visitor then sees the proxy's error page.
- The log then has the line `Too many unfinished requests at once`, with how many ended early, at most once a minute for each process. It names no address and no path.
- Someone who is not signed in may send at most 16 KiB in the body of a request (`SIGNED_OUT_MAX_BODY_BYTES` in `financial_planner/settings.py`). Unless a larger one ends while it waits (see above), the app answers it by its header, without reading the body: a page for members sends the visitor to sign in, a public page answers with status 413, and an address that leads nowhere answers as it does without a body. Keep `SMALL_BODY_BYTES` in `financial_planner/request_worker.py` at least as large.
- A process that takes fewer than 64 connections, or fewer than four for each thread, says so in the log when it starts (`This process takes only`). That happens with very few open files or very many threads.

### Answers that nobody reads

An answer ends, and with it the connection, when some of it is still to be sent and the client has taken nothing for 60 seconds. Until then it keeps its thread. What fits into the buffers of the connection counts as sent, so an answer that fits as a whole frees its thread at once and does not end this way. As long as the client takes something, sending may last as long as it needs, unless other requests need the thread (see below). A client that takes only a few KiB a second may count as taking nothing. Time in which the app itself is still working does not count.

Only answers too large for the buffers of the connection wait for the client at all, such as a receipt or a large export. The size depends on the connection: often from about 500 KB, but far less when the client takes in only little at a time. As long as every request has a thread, all of them may wait. When a request finds no free thread, at most half of the threads of a process, two of four, may go on waiting for clients, and only one while two uploads are being read. With `GUNICORN_THREADS=1` that one may. The others end early, so with at least 3 threads slow clients alone do not keep a page waiting. A page can still wait while the app itself is working in the other threads, for example on long chat answers or on looks that hang: this limit does not count those threads.

- The answer whose client has taken nothing for the longest time ends first. Clients that took something in the last 2 seconds count as equal. Of those the answer ends whose client has taken least since it had to wait, so one that is read steadily outlasts ones that nobody reads. Up to 64 KiB count as nothing, as the client's system takes that much by itself; among such answers the one that has waited longest ends. In the first moments of a download the two look the same.
- Three slow downloads of that size at the same time in one process all arrive while the fourth thread is enough for everything else. When more requests come at the same moment, one of the three ends, even if its client reads steadily.
- A single download is never ended this way.

The log then has a line that starts with `An answer ended early`, with the reason, the method and the path of the request. A path that mentions `break-glass`, as a one-time sign-in link does, is left out as a whole. The access log usually shows such an answer too, with the status it began with, usually 200.

## Backups

The backup container runs `pg_dump` in PostgreSQL custom format every night at 3:30 AM in `TZ` (default `America/New_York`), set by `BACKUP_CRON` (default `30 3 * * *`). `BACKUP_CRON` must use printable ASCII characters, with only ASCII spaces or tabs separating its five numeric cron fields: minute 0–59, hour 0–23, day 1–31, month 1–12, and weekday 0–6 (0 is Sunday). The allowlist contains forms where BusyBox and standard cron agree: each field accepts `*`, a number, an ascending range `a-b`, and comma lists. One of day-of-month / day-of-week must be literally `*`; an explicit full range or list does not count as that wildcard. Combining two non-wildcard day fields, such as `30 3 1 * 0-6` or `30 3 1,15 * 0,1,2,3,4,5,6`, is rejected because the schedulers can join those fields differently. Every numeric token (a value, either range endpoint, or a step) must contain one or two ASCII digits; three or more digits are rejected even when they are leading zeros. Steps are allowed only in minute, hour and month, on `*` or an explicit range (for example `*/15` or `5-20/5`). Every step form is rejected in day-of-month and day-of-week, including inside lists: BusyBox and standard cron can select different days, as with day-of-month `*/31`. Allowed steps must be between 1 and that field's width (`max - min + 1`): at most 60 for minutes, 24 for hours and 12 for months. These limits prevent BusyBox's C integer conversion from changing a large step into a different schedule. Bare-number steps such as `5/10` and weekday `7` are rejected, including inside lists and range endpoints, because BusyBox interprets them differently from the SimpleFIN scheduler. Values are rejected rather than rewritten. Use numbers rather than names such as `MON` or `JAN`. Unlike the Python-evaluated SimpleFIN schedule, the backup schedule rejects Unicode whitespace (including non-breaking spaces), non-ASCII digits and all control characters except tab, because BusyBox reads the installed crontab directly. Line breaks are also refused; the schedule must stay on one line. At startup the backup container validates the schedule before writing its crontab; an invalid value prints one error naming `BACKUP_CRON` and the bad field to stderr and exits non-zero. Check `docker compose logs backup`, correct the value and recreate the container. This validates field syntax and bounds, not whether a date such as February 31 exists. A Sunday dump is also copied into `weekly/`. Do not schedule `BACKUP_CRON` between 01:00 and 02:59 local time. The scheduler (BusyBox `crond`) matches local clock times and does not catch up: on the spring-forward Sunday a 2:00 AM run never fires, which skips that night's dump and that week's weekly copy and raises a false backup alert; on the fall-back Sunday a 1:00 AM run fires twice. 3:30 AM exists exactly once on every day of the year. A dump is published atomically only after `pg_restore --list` verifies it. The same run then archives `$RECEIPTS_DIR` as `financial_planner_TIMESTAMP.receipts.tar.gz` next to that dump, with the same 14 nightly and 8 weekly copies. Receipt deletes only drop the database row; files stay on disk for about two days, so a file removed from the dump between those steps is still present for the archive. Backups keep those files until they rotate out. Each run also writes `financial_planner_TIMESTAMP.sha256`, the SHA-256 of the dump and the receipts archive, and signs it with `ssh-keygen -Y sign` as `financial_planner_TIMESTAMP.sha256.sig`. The first run creates the Ed25519 signing key at `$BACKUP_DIR/signing/backup-signing-key`, with the public half in `backup-signing-key.pub`. The private key never leaves the tower. `restore.sh` refuses a dump or receipts archive that does not match a manifest signed by that key; see the restore steps below. Pruning keeps the newest 14 files of each kind in `nightly/` and 8 in `weekly/`. Each run writes `$BACKUP_DIR/health/status` with the last success time, dump name, size, table count, last error, and the weekly restore check result. The app and background containers mount `$BACKUP_DIR/health` read-only (and `$BACKUP_DIR/audit/application` for the audit journal) and raise an in-app alert to operators if no dump has succeeded in 26 hours or the last run failed, including an off-site upload failure or a failed or overdue restore check.

Set `OPERATOR_USERNAMES` in `production.env` to a comma-separated list of member usernames; case and surrounding spaces do not matter. If it is empty, the earliest-created member is the operator. Operators see last local and off-site success times on Settings → Data. Other members do not. Alerts name no file contents and fire at most once per local calendar day until a run succeeds.

### Weekly restore check

`pg_restore --list` proves a dump is readable, not that it restores. So once every `RESTORE_CHECK_INTERVAL_DAYS` (default 7) the backup run also restores the dump it just published into a scratch database, `financial_planner_restore_check`, on the same PostgreSQL server. It uses `ops/backup/verify-restore.sh` as `POSTGRES_USER`. The check:

- drops any leftover scratch database, creates a new one, and runs `pg_restore --no-owner --no-privileges --exit-on-error` into it;
- compares the number of restored tables with the dump's `TABLE DATA` entries (the status file's `table_count`), and checks that `django_migrations`, `finance_account`, `finance_person`, and `finance_transaction` exist;
- always drops the scratch database afterwards, whether it passed or failed.

It covers the database only, not the receipts archive, and never starts the app or runs migrations against the scratch copy. A pass sets `restore_check_at` in the status file. A failure sets `restore_check_error` to a short fixed message (never pg_restore output, which can quote row values) and the run exits non-zero. The dump stays published, off-site copying still runs, and the next nightly run tries the check again. The status file also records `restore_check_interval_days` so the app knows whether the check is on and when it is overdue. Set `RESTORE_CHECK_INTERVAL_DAYS=0` to turn the check off.

Operators get the backup alert "The weekly restore check failed" when `restore_check_error` is set. They get "The restore check is overdue" when the check is on and its last pass is more than one day past the interval (8 days with the weekly default). Settings → Data shows the last restore check, `Never`, or `Off`. A status file written before this release has no restore check fields and counts as never checked, not as a failure; the next nightly backup runs the first check.

The check needs a server at least as new as the backup image's `pg_restore` (18). `pg_restore` 17 and later always sends `SET transaction_timeout`, which a PostgreSQL 16 server rejects. So against 16 (for example while running `ops/postgres16-rollback.yml`) the check fails with "PostgreSQL 16 server is older than pg_restore 18". That message is accurate: `restore.sh` can't restore onto that server either. Finish the upgrade below, or set `RESTORE_CHECK_INTERVAL_DAYS=0` until then.

When the check fails:

1. Read the message on Settings → Data or in `python3 scripts/prod_signals.py backup-status "$BackupDir/health/status"`, and the backup logs (`docker compose --env-file "$Config" logs --tail 50 backup`).
2. Run the check by hand against the newest dump: `docker compose --env-file "$Config" run --rm backup /opt/financial-planner/verify-restore.sh /backups/nightly/<newest dump>`. If it passes now, the failure was transient (for example, the server was restarting). The next scheduled check clears the alert.
3. If it fails again, treat that dump as unusable: confirm an older dump restores with the same command, and take a fresh manual backup (see below) and check it. A table count mismatch or a missing core table usually means the dump was taken from the wrong database or during a broken migration; investigate before relying on any newer dump.

### Encrypted off-site copy

When both `OFFSITE_RCLONE_REMOTE` and `OFFSITE_AGE_RECIPIENT` are set, each verified dump and its receipts archive are encrypted with `age` to that public key and uploaded with rclone. Remote nightly and weekly prefixes keep the same 14 and 8 file retention per kind, pruned by name. An upload failure is recorded in `offsite_error` (the local dump stays published) and alerts operators. A configured off-site copy whose last success is older than 26 hours is also unhealthy.

1. Install rclone on a trusted machine, run `rclone config`, and save the file outside the checkout. Set `OFFSITE_RCLONE_CONFIG` in `production.env` to that path (an absolute Linux path). The backup container mounts only that file, read-only, as `/config/rclone.conf`. Leave the variable unset to use the committed empty placeholder.
2. Create an age key pair on a trusted machine (`age-keygen`). Put the **public** key in `OFFSITE_AGE_RECIPIENT`. Keep the private key in a password manager. The private key must never live on the tower.
3. Set `OFFSITE_RCLONE_REMOTE` to the rclone destination, for example `b2:bucket/financial-planner` or `drive:financial-planner-backups`. Recreate the backup container after editing `production.env`.
4. After the first backup run, store `$BACKUP_DIR/signing/backup-signing-key.pub` in the password manager next to the age private key. A restore after losing the tower needs it to verify downloaded files. The private signing key is never uploaded; do not copy it off the tower.
5. Protect old copies on the remote. `age -r` encrypts but does not authenticate: anyone who can write to the remote can replace a file with one encrypted to the same public recipient. The signed manifest catches that at restore time but cannot bring back a deleted or overwritten copy. Turn on object versioning and keep prior versions for longer than 14 days (for example a B2 lifecycle rule that keeps hidden versions for 30 days); the nightly prune then only hides old copies. A write-only credential or object lock that forbids deletes also works, but remote pruning then fails and raises the off-site alert every night, so prune old copies from a trusted machine and expect that alert. Each upload also sends the manifest and its signature in the clear; they hold only file names and digests.

Example remote names include Backblaze B2, Google Drive, and OneDrive. A NAS can be another rclone remote later.

Run and verify an extra backup before an upgrade or restore drill:

```bash
docker compose --env-file "$Config" run --rm backup /opt/financial-planner/backup.sh
ls -l "$BackupDir/nightly"
python3 scripts/prod_signals.py backup-status "$BackupDir/health/status"
docker compose --env-file "$Config" logs --tail 50 backup
```

The backup directory is a bind mount from the second disk, not part of the database volume or image. Monitor that disk's free space and confirm new nightly files appear.

## Restore into a fresh database volume

Use a fresh named volume so the old database remains available for investigation or rollback. The commands below cause downtime and assume `BACKUP_DIR` still points to the directory containing the selected dump. For an off-site copy, download the `.dump.age` file, the matching `.receipts.tar.gz.age` file, and `financial_planner_YYYYMMDDTHHMMSSZ.sha256` with its `.sha256.sig`. Decrypt both archives with the age private key, then verify them against the signing public key saved in the password manager, never one downloaded from the remote:

```bash
age -d -i "$AgeIdentity" -o financial_planner_YYYYMMDDTHHMMSSZ.dump financial_planner_YYYYMMDDTHHMMSSZ.dump.age
age -d -i "$AgeIdentity" -o financial_planner_YYYYMMDDTHHMMSSZ.receipts.tar.gz financial_planner_YYYYMMDDTHHMMSSZ.receipts.tar.gz.age
printf 'financial-planner-backup %s\n' "$(cat "$SigningPublicKey")" > allowed_signers
ssh-keygen -Y verify -f allowed_signers -I financial-planner-backup -n financial-planner-backup -s financial_planner_YYYYMMDDTHHMMSSZ.sha256.sig < financial_planner_YYYYMMDDTHHMMSSZ.sha256
sha256sum --check financial_planner_YYYYMMDDTHHMMSSZ.sha256
```

`ssh-keygen` must print `Good "financial-planner-backup" signature`, and `sha256sum` must report OK for both files. Copy the decrypted dump, receipts archive, manifest and signature into `/path/to/financial-planner-backups/nightly/` (or pass the dump path to `restore.sh`; the other three files must sit next to it). `restore.sh` checks them again before touching the database. It reads the public key from `$BACKUP_DIR/signing/backup-signing-key.pub`. On a rebuilt tower, save the public key from the password manager to a file under `$BACKUP_DIR` and add `-e BACKUP_SIGNING_PUBLIC_KEY=/backups/<that file>` to the `docker compose run` restore command. Do not copy the age private key onto the tower.

`restore.sh` refuses, before restoring anything, when the manifest or signature is missing, the signature does not verify, or either file's digest differs from the manifest. It also refuses a receipts archive containing an absolute path, a `..` component, a link or a device, whether or not the manifest verified. Dumps from before this release have no manifest: after confirming where such a file came from, add `-e RESTORE_ALLOW_UNVERIFIED=1` to restore it with a warning. The override never relaxes the receipts filter. If a sibling receipts archive is present, restore puts it into `RECEIPTS_DIR`; if that archive is missing (backups from before receipts were archived), the database is still restored and the live receipts directory is left unchanged. Continue with the local procedure.

1. Choose a known-good file and stop writers:

   ```bash
   Config='/path/to/financial-planner-config/production.env'
   Dump='financial_planner_YYYYMMDDTHHMMSSZ.dump'
   docker compose --env-file "$Config" stop app backup background db
   ```

2. In `production.env`, change `POSTGRES_VOLUME_NAME` to a new name such as `financial-planner-postgres-data-restored-YYYYMMDD`. Change `RECEIPTS_VOLUME_NAME` to a matching new receipts volume such as `financial-planner-receipts-restored-YYYYMMDD`. Do not delete or reuse the old volumes.

3. Start empty PostgreSQL, restore, and start the application:

   ```bash
   docker compose --env-file "$Config" up -d db
   docker compose --env-file "$Config" run --rm backup /opt/financial-planner/restore.sh "/backups/nightly/$Dump"
   docker compose --env-file "$Config" up -d app backup background
   docker compose --env-file "$Config" ps
   curl --fail --silent --show-error https://BASEMENT-PC.MAGICDNS-NAME/health/
   ```

4. Sign in and verify expected synthetic or real records according to the purpose of the restore. Keep the old volume until the owner explicitly accepts the restored database. Volume deletion is intentionally not part of this runbook.

## Upgrades and migrations

When deploying #249 for the first time, take the usual verified backup, then
**while the old revision's Compose file is still checked out**, stop the old
background services:

```bash
docker compose --env-file "$Config" stop simplefin-sync ai-jobs
```

Check out the approved revision, build `app backup background`, and use
`docker compose --env-file "$Config" up -d --remove-orphans` once. This removes
the stopped `simplefin-sync` and `ai-jobs` containers and starts `background`.
Do not run both generations of background services together. This PR adds no env variable,
database migration, volume rename, or data conversion. Startup still applies
any pending main migrations, including 0053 from #252 if not already deployed. The new
container receives all existing AI, SimpleFIN, SMTP, timezone, receipt and backup
health settings. Gunicorn adds `--preload` and retains two gthread workers,
four threads per worker and the 660-second timeout. The app and background
container limits are 1 GiB and 512 MiB respectively; PostgreSQL remains uncapped.

The background runner imports Django once, then starts separate batch-job,
chat and daily-pass threads. A stopped lane terminates the process, even if a
chat executor is still waiting, so `restart: unless-stopped` restarts every lane.
It reports Up rather than an HTTP health check and still waits for the migrated
app to become healthy. Existing queued/stale-job and chat recovery rules apply.

Batch AI concurrency (#247) adds migration 0055 for due/stale job indexes.
`AI_JOB_POLL_SECONDS` defaults to 2 and `AI_JOB_WORKERS` defaults to 3, with a
hard maximum of 3. If a protected env file explicitly sets the old 15-second
poll, update that value to 2 when deploying this release. The pool belongs to
the existing background process; the chat and daily lanes stay independent,
and its 512 MiB limit stays in place. A restart resumes saved sessions after
the existing session-timeout plus stale-margin window; it does not create a
replacement session for a job that already has one.

Per-member AI lane limits (#306) add migration 0063, a nullable per-turn chat
deadline. The new optional settings `AI_CHAT_MAX_PENDING_PER_MEMBER` (3),
`AI_CHAT_MAX_CONVERSATIONS` (50), `AI_CHAT_TURN_MAX_SECONDS` (session timeout
plus stale margin) and `AI_JOB_MAX_QUEUED_PER_MEMBER` (12) need no env change.
Turns already claimed before the upgrade have no deadline and keep the existing
heartbeat recovery.

Calculated past balances (#636) add migration 0078, which adds `calculated` to `BalanceSnapshot.source` and to its check constraint. It changes no existing row and needs no env change. Rolling it back (`python manage.py migrate finance 0077`) deletes every calculated balance first, because the old constraint allows only `simplefin` and `manual`; members can calculate them again after a later upgrade. SimpleFIN and manual balances are untouched either way. Take the usual verified manual backup before deploying it.

Refund links and transfer pairs (#1071, #1091, #1096) add migration 0110, two nullable columns; it changes no row and needs no env change. Stop the old background process before `up -d` in the steps below:

```bash
docker compose --env-file "$Config" stop background
```

Otherwise it can still run for some seconds beside the new app. If it un-pairs two rows that the new app has just marked as a transfer, both lose their category: the new release no longer fills the columns that the old one restores from. `up -d` starts the new `background`.

Review release notes and take a verified manual backup first. **If the release adds a migration (any new file under `finance/migrations/` since the running revision), deploy only after the [deploy rehearsal](#deploy-rehearsal) prints PASS for it.** Then, in the checkout on `main`, note the running revision, pull the approved one, and run:

Use a Bash subshell so the event recorder is stopped on success, failure or interruption:

```bash
(
  set -euo pipefail
  umask 077
  Config='/path/to/financial-planner-config/production.env'
  PreviousSha="$(git rev-parse HEAD)"
  printf '%s\n' "$PreviousSha" > /path/to/financial-planner-config/revision-before.txt
  git pull --ff-only origin main
  export GIT_SHA="$(git rev-parse HEAD)"
  DeployStart="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  EventLog="$(mktemp /path/to/financial-planner-config/deploy-events.XXXXXXXX.log)"
  Recorder=''
  trap 'if [ -n "$Recorder" ]; then kill "$Recorder" 2>/dev/null || true; wait "$Recorder" 2>/dev/null || true; fi' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  docker events --since "$DeployStart" --filter type=container \
    --filter label=com.docker.compose.project=financial-planner \
    --filter event=create --filter event=start \
    --format '{{.TimeNano}} {{.Action}} {{.Actor.ID}}' > "$EventLog" &
  Recorder=$!
  docker compose --env-file "$Config" build --pull app backup background
  kill -0 "$Recorder"  # recorder must still be running before up
  docker compose --env-file "$Config" up -d
  docker compose --env-file "$Config" ps
  python3 ops/post-deploy-check.py --config-path "$Config" --since "$DeployStart" --event-log "$EventLog"
)
```

`Recorder` records the deploy's container `create` and `start` events into `EventLog` as they happen. Start it before `up -d` and keep it running until the check exits. `--since` also retrieves events since the recorded start if the connection takes a moment. Docker's own event history is bounded; other containers can push the deploy out of it within the check's two minutes (#717). Without `--event-log` the check falls back to that history and fails when it no longer reaches the deploy.

The check requires each new container's last recorded start to be no older than its `StartedAt`, compared to the nanosecond with no tolerance. A set `FinishedAt` independently proves a running new container stopped and started again. If evidence is missing or incomplete, investigate the recorder and repeat with a fresh deploy start and log; a log contains only event times, event names and container IDs. The trap stops only this subshell's recorder and preserves its log for diagnosis.

Starting the new app applies all pending Django migrations before Gunicorn accepts traffic. `background` waits for the app to report healthy, so it never runs against a database that has not been migrated yet. The one-shot `config-check` runs `background`'s image (`financial-planner-background`), so building `background` is what updates it; there is no separate `config-check` image to build.

`ops/post-deploy-check.py` only reads. It takes about two minutes and exits non-zero with one line per problem: `/health/` not 200; the deployed SHA (the `X-App-Revision` header and the image label of `app`, `backup`, `background` and the exited `config-check`) not `origin/main`; a container not running or restarting; any traceback logged since `DeployStart`; or the backup status file missing or in error. [Production signals](production-signals.md) explains each signal. A line saying a service "runs an image built from" an older SHA means it was not recreated, as `backup` has done: recreate it with `docker compose --env-file "$Config" up -d --force-recreate <service>` and run the check again with a fresh `DeployStart`.

If any other check fails, roll back. In the operator shell, set `Config` to the protected env-file path again if needed; variables in the deploy subshell do not persist.

1. Inspect bounded logs with `docker compose --env-file "$Config" logs --tail 100 app background db`; do not repeatedly restart or run migrations by hand.
2. Keep a copy of the check and its helper outside the checkout, because the previous revision may predate them:

   ```bash
   Tools='/path/to/financial-planner-config/post-deploy-tools'
   install -d -m 700 "$Tools/ops" "$Tools/scripts"
   cp ops/post-deploy-check.py "$Tools/ops/"
   cp scripts/prod_signals.py "$Tools/scripts/"
   ```

3. Read the saved revision with `PreviousSha="$(cat /path/to/financial-planner-config/revision-before.txt)"`. Stop the app and background writers. If the failed release applied migrations the previous code cannot run against, restore the pre-upgrade dump into fresh database and receipts volumes using the procedure above, keeping writers stopped until the previous code is ready.
4. Return to the previous code with `git checkout --detach "$PreviousSha"` and set `export GIT_SHA="$PreviousSha"`. Repeat the subshell above from `DeployStart` onward, building and starting the previous revision, and replace its check command with `python3 "$Tools/ops/post-deploy-check.py" --config-path "$Config" --since "$DeployStart" --expected-sha "$PreviousSha" --event-log "$EventLog"`. Do not pull `main` during rollback. If the revision predates `config-check` (#560), use `up -d --remove-orphans` so the failed release's exited check is removed.
5. A revision older than #537 builds images without a SHA label or header; add `--skip-revision` only for it and confirm `git rev-parse HEAD` matches `PreviousSha`. Open an issue with the first run's failing lines, which contain no financial data.

**Going back past migrations 0109 and 0110 (#1067, #1091, #1096).** The previous releases run on the new schema, but two things need a statement. Take the usual dump first, run them with the app and background writers stopped, for example with `docker compose --env-file "$Config" exec -T db psql -U financial_planner -d financial_planner -c "..."`, and do not reverse the migrations: that drops the category and source stored on every refund link, so a later unlink leaves those refunds uncategorized. Both statements, and what happens without them, were tried on PostgreSQL 16 with synthetic rows on 2026-12-26.

- *Before starting a release without 0110.* Undoing a transfer pair changes no category since #1096, so the two `leg_*_category_id_at_mark` columns are no longer filled. The older code still writes them back when a member or the app un-pairs the rows, so both rows of a pair marked in between would lose their category. Fill them first:

  ```sql
  UPDATE finance_transferpair AS pair
  SET leg_a_category_id_at_mark = a.category_id, leg_b_category_id_at_mark = b.category_id
  FROM finance_transaction AS a, finance_transaction AS b
  WHERE a.id = pair.leg_a_id AND b.id = pair.leg_b_id AND pair.status IN ('auto_marked', 'confirmed');
  ```

- *Before going forward again, only if the release you went back to had no 0109.* If it had 0109, skip this: its times are right, and clearing them can drop a member's latest decision. Without 0109, a pair that a member confirmed there has no `decided_at`, so an older pair that has a time would take its row back at the first refresh. Clear the times; the pair that holds a row then keeps it:

  ```sql
  UPDATE finance_transferpair SET decided_at = NULL;
  ```

- Refund links made by a release without 0110 store no earlier category, so unlinking such a refund later leaves it uncategorized, as for links from before #1091. An older release also doesn't update the category stored on a link, for example when a rule is reversed there.

**Going back past migration 0111 (#1111).** No statement is needed: the previous releases run on the new schema, and the database fills the new column in for the rows they add. Do not reverse the migration, which would forget which draw-downs the app had put back. While the older release runs, money that the app put back stays in its fund, the history shows it as "Undone", and nothing is put back or drawn down again when a transfer mark changes. The first daily pass after going forward again catches up.

The `Docker smoke test` workflow (`.github/workflows/docker-smoke.yml`, called from `ci.yml` and needed by the `gate` job) runs on every pull request from this repository and every push to `main`, including Dependabot's, with no path filter. `scripts/docker-smoke.sh` builds the images and starts `db`, `app`, `backup` and `background` (after the one-shot `config-check`) from `compose.yml` with dummy values (a database password, `DJANGO_SECRET_KEY` and `FIELD_ENCRYPTION_KEY` generated for each run), a dummy `SIMPLEFIN_SYNC_CRON` and `BACKUP_CRON`, and throwaway volumes under the `fp-smoke` project. It requires `app` to report healthy and `/sign-in/` to return 200 (a redirect to first-run setup on an empty database). It then requires `backup` and `background` to stay `running` with `RestartCount` 0 for 90 seconds, checked every 5 seconds and once more when the time is up, and no Python traceback in any container's logs in that window. It builds only `app backup background`, as the upgrade does, and requires the `config-check` container to have run `background`'s image and revision. Before starting services, it generates reference masks using the actual `parse_five_field_cron` function in the built background image, then runs one stdlib contract test in the built backup image. The same backup grid used by deployment tests is fed to BusyBox `crond` itself, and EVERY accepted schedule's parsed field masks must equal the standard cron reference masks (comparing calendar days 1–31; BusyBox's unused day-zero bit is excluded). This checks the actual parser without waiting for a cron tick or running a backup. It also compares the combined firing dates for every accepted case over the full leap year 2028. The BusyBox half uses the actual raw parsed arrays, retaining day-of-month bit 0, with a source-model port of BusyBox 1.37.0: `miscutils/crond.c:336-360` (`FixDayDow`, called at `miscutils/crond.c:570`) and `miscutils/crond.c:889` / `miscutils/crond.c:910-914` (`flag_starting_jobs` and its month/day predicate). This fallback is weaker than a real `crond` run with a fake clock: the image installs no fake-clock tool or compiler, and this check does not execute the daemon's post-parse day-matching code. It runs the manual backup command above and restores the dump with `verify-restore.sh`. Finally it runs `docker compose up -d` on the whole stack with `SIMPLEFIN_SYNC_CRON` set to `30 6 * * MON-FRI` and then `60 6 * * *`, watches `background` under its normal `restart: unless-stopped` policy, then waits for the `app` container that `up` left to report healthy, reads `/health/` and reads `backup`'s state. It starts and creates nothing after that `up`, so it cannot repair what the `up` left. It records each case and judges them with `tests/docker_smoke_invalid_cron.py`, run with pytest in a one-off `python:3.15-slim` container that installs the hashed `requirements-test.lock` (the production image carries no test tools, #758): `up` must exit non-zero naming `config-check`; `docker compose logs config-check` must hold the error itself (for example `ValueError: SIMPLEFIN_SYNC_CRON has a minute outside 0-59`), not only a traceback's source lines naming the variable; `background` must never run and never restart; `backup` must still be `running` with `RestartCount` 0; and `app` must be healthy, not stopped or absent, with `/health/` starting `ok` and naming `SIMPLEFIN_SYNC_CRON` (#560). It never touches the tower and refuses to run as the `financial-planner` compose project. It passes docker only `PATH`, `HOME` and the `DOCKER_*` connection settings, so an exported `POSTGRES_VOLUME_NAME`, `RECEIPTS_VOLUME_NAME`, `BACKUP_DIR`, `OFFSITE_*` or `COMPOSE_FILE` cannot reach it, names `compose.yml` explicitly so no override file applies, and stops before building or starting anything (and so before any `down --volumes`) unless `docker compose config` resolves every named volume into the smoke project and every writable bind mount into its temporary directory.

Image/source check by the orchestrator on 2026-11-30: the pulled `postgres:18-alpine` was Alpine 3.24.2 with BusyBox v1.37.0 (Alpine package `busybox 1.37.0-r31`). Alpine aports `3.24-stable` applies no patch to `crond`, so the cited source is upstream `busybox-1.37.0.tar.bz2`, SHA-256 `3311dff32e746499f4df0d5df04d7eb396382d7e108bb9250e7b519b837043a4`. The image tag is not digest-pinned: a later pull can carry a newer BusyBox. These citations describe 1.37.0; the CI contract still checks the parser in whichever image was actually built.

A PostgreSQL major-version change cannot use these steps. Follow [PostgreSQL 16 to 18 upgrade](#postgresql-16-to-18-upgrade) instead.

### Deploy rehearsal

The production entrypoint runs `migrate --noinput` at container start, so without a rehearsal a release's migrations first meet real rows in production (#391 crashed on exactly that path). The weekly restore check proves a dump restores but never migrates it. `ops/deploy_rehearsal.py` (#538, ported to stdlib Python in #789) migrates last night's dump with the candidate release in a throwaway stack first. Run it on the Linux host with `python3` (3.10 or newer, no packages to install) from the checkout, before the upgrade steps above, for every release that adds a migration:

```bash
Config='/path/to/financial-planner-config/production.env'
git fetch origin
git diff --stat HEAD origin/main -- finance/migrations   # any new file means: rehearse first
python3 ops/deploy_rehearsal.py --candidate origin/main --config-path "$Config"
```

`--candidate` is any git revision in the checkout (a SHA, a tag or `origin/main`). The candidate's compose project never runs on the host's own Docker daemon. The script starts a [daemon of its own](#the-isolated-daemon) for each run, and every docker and compose command for the candidate runs inside it. The script:

1. checks out the candidate with `git archive` into a new temporary directory and builds its `app`, `backup` and `background` images under a throwaway Compose project, `fp-rehearsal-<random>` (or `--project-name fp-rehearsal-...`), with its own volumes, a free loopback port, a temporary `BACKUP_DIR` and dummy secrets. It reads only `BACKUP_DIR` from `$Config`. It refuses any project name without the `fp-rehearsal-` prefix, and so `financial-planner`, before it starts and again before `down --volumes`. Like the Docker smoke test, it gives docker only `PATH`, `HOME`, `TMPDIR`, `XDG_RUNTIME_DIR` and the `DOCKER_*` and `BUILDKIT_*` settings, and stops before building, and so before anything it would tear down, unless the candidate passes the [storage allowlist](#what-the-rehearsal-lets-a-candidate-mount). The temporary directory, the work directory below, gets a random name unrelated to the project name and is created exclusively, readable only by you, so it is never one another user created or planted links in. It records the work directory's device and inode when it creates it and empties or deletes nothing there if that changed, for example because the directory was swapped for a link; a work directory under a parent another account can write, without the sticky bit, is outside what it defends, so leave `TMPDIR` at `/tmp` or point it at a directory only you can write;
2. copies the newest nightly dump that has a signed manifest (`$BACKUP_DIR/nightly/financial_planner_*.dump` with `.sha256` and `.sha256.sig`, plus its receipts archive) and `$BACKUP_DIR/signing/backup-signing-key.pub` into the work directory, then restores it into the throwaway database with the candidate's `restore.sh`, which verifies the signature against that key. The nightly directory and files are root-only, so short containers of the same pinned image on the host's Docker list it and copy the chosen files, run as root with no network, the nightly directory and key mounted read-only (`--mount`, which fails rather than creating a missing path). `BACKUP_DIR` itself never reaches the isolated daemon. A `--dump-path` file is copied in directly;
3. counts every table's rows (`row-counts.sh`), starts the candidate `app`, which applies the pending migrations, waits up to `--migrate-timeout-seconds` (900) for it to report healthy, and counts again;
4. starts the rest of the stack, takes one backup of the migrated database (with its restore check), then runs `reconcile_balances --json` and `ops/post-deploy-check.py` against the throwaway project, with `--stable-seconds` (60) as that check's wait;
5. always tears down, on failure or Ctrl+C too: `down --volumes --remove-orphans` for the throwaway project and empties the backup tree, both in the isolated daemon, then removes the isolated daemon's container and data volume, which takes every image, volume and container of the run with them, confirms on the host's Docker that neither is left, and deletes the temporary directory. It removes only the container and volume this run created; a removal that fails, or a listing it cannot read, is a FAIL, never taken for "gone".

#### The isolated daemon

The owner chose on 2026-10-28 (#538) to run the rehearsal in a Docker daemon of its own, after six review rounds each found a new way for a candidate's compose file past the allowlist below (the last: a service in an inactive `profiles:` group, which `docker compose config` leaves out but `build` and `run backup` select by name). Each run starts `docker:29-dind-rootless`, pinned by digest in `ISOLATED_IMAGE`, as `fp-rehearsal-<random>-isolated` on the host's Docker:

- **Rootless, not privileged.** dockerd runs as the image's uid 1000 inside a user namespace, so a container's root is uid 1000 on the host, the same account the operator runs the script as. The container is not `--privileged`. It gets the host's `rootlesskit` AppArmor profile (Ubuntu ships it) to create its user namespace, `/dev/net/tun` for slirp4netns, and an unconfined seccomp profile and `/proc` so it can mount `/proc` for its own containers. A `privileged: true` service cannot even start in it.
- **One host directory.** Its only mounts are a new data volume, `fp-rehearsal-<random>-isolated-docker`, and the work directory at its own path, because compose sends bind sources as host paths. Production's containers, volumes, `BACKUP_DIR`, `$Config` and the host's Docker socket do not exist inside it. A candidate bind to anywhere else names a path in the isolated container's own filesystem, never the host's.
- **The clients run inside it too.** The daemon's socket is `/home/rootless/docker.sock` in the isolated container's own filesystem, and every docker and compose command for the candidate runs there through `docker exec`. No host process connects to a socket path a candidate could replace with a link to the host's socket (review of 1884e63), and every file compose reads for the candidate, such as a build context or Dockerfile, resolves in a filesystem that holds nothing of the host's but the work directory. `post-deploy-check.py` and `prod_signals.py` get a `docker` first on `PATH`, written to a new directory outside the work directory, that runs each command the same way, and the same short list of environment variables docker itself gets.
- **Its own network.** The isolated container uses the host's network, so the app's `127.0.0.1` port reaches the host for the health check. Its containers sit behind slirp4netns with the host's loopback disabled. They can reach the internet, which builds need, and the LAN like any other client, but not services listening only on the host's `127.0.0.1`.
- **The host's Docker** gets only the script's own commands: `info`, `compose ls` for the production status, listing, creating, starting and removing the isolated container and its volume, `docker exec` into it, and listing and copying a nightly dump. It never runs the candidate's compose project or builds its images. A container or volume that already has the isolated daemon's name, another rehearsal's under the same `--project-name` for example, refuses the run; it is neither reused nor removed.

Requirements on the host: run the script as uid 1000, the account the image's daemon runs as, because the work directory is readable only by its owner. The host needs `/etc/apparmor.d/rootlesskit` loaded, which Ubuntu 24.04 and later ship, and unprivileged user namespaces enabled. It must be able to pull the image and, inside it, the candidate's base images, since the isolated daemon starts empty each run. When the daemon cannot start or answer within two minutes, the rehearsal fails before it builds anything. The residual risk is the container boundary itself: code that escapes the user namespace inside the isolated container runs as uid 1000 in the host's network namespace with the work directory, which is a kernel bug, not a compose setting. To move to a newer image, pull it, put its digest in `ISOLATED_IMAGE`, and rehearse a known-good release with a synthetic dump first.

#### What the rehearsal lets a candidate mount

The isolated daemon above is what keeps a candidate away from production. The allowlist stays as a second line, and as a clear refusal for a compose file that asks for more than a rehearsal needs. It is not complete on its own: it judges the model `config` prints, which leaves out a service in an inactive profile.

Rounds 1 to 5 of #582's review each found another way for a candidate's compose file to reach production storage or secrets, through `volumes_from`, then through an `env_file` or `dockerfile` path outside the work directory, and then through a `compose.yml` committed as a symlink to a compose file elsewhere on the host. So the check is an allowlist: anything it does not name stops the rehearsal before the build, and nothing is torn down. It runs on the candidate's own `compose.yml` and on what `docker compose config --no-env-resolution` resolves from it with the rehearsal's settings (`-f` names that file alone, so no override file or `COMPOSE_FILE` adds another). Without `--no-env-resolution`, compose would read each service's `env_file` from the host and fold it into `environment`, a key the check allows, so the `env_file` key would no longer be there to refuse. Compose before 5 (2.38 on the CI runners, for example) reads every `env_file` and drops the key even with `--no-env-resolution`, so the check also refuses `env_file` in the file's text, below, before `config` runs.

- **Mounts.** Each service may mount only: a volume declared at the top level that is new and a plain `local` volume named `<project>-...` or `<project>_...`; a bind whose source, every symlink followed, lies under the work directory, read-only or not (a read-only bind of the Docker socket still drives the daemon); and `tmpfs`. An `external` volume, another driver, any `driver_opts` (such as `type=none`, `o=bind`, `device=...`, which can put real storage behind a prefixed name), a volume that already exists under one of the generated names, an anonymous or undeclared volume, a bind whose path cannot be resolved or examined, any other mount type (`npipe`, `image`, `cluster`) and any mount option beyond `bind.create_host_path`, `volume.nocopy`, `volume.subpath`, `tmpfs.size` and `tmpfs.mode` are refused.
- **Refused service keys.** `volumes_from`, `devices`, `privileged`, `cap_add`, `userns_mode`, `extends` and `env_file` in any form (a string, a list, or the long form with `path` and `required`; compose reports all three as the long form); `pid`, `ipc` or `network_mode` set to `host` or `container:...`; and any `security_opt` other than `no-new-privileges`.
- **Known keys.** Top level: `name`, `services`, `volumes`, `networks`. Per service: `build`, `command`, `cpus`, `depends_on`, `entrypoint`, `environment`, `expose`, `extra_hosts`, `healthcheck`, `image`, `init`, `ipc`, `mem_limit`, `mem_reservation`, `network_mode`, `networks`, `pid`, `ports`, `pull_policy`, `restart`, `security_opt`, `stop_grace_period`, `stop_signal`, `tmpfs`, `user`, `volumes`, `working_dir`. Any other key, such as `labels`, `secrets`, `configs` or an `x-` extension, is refused by name, and so is a value of another shape than compose prints, such as a list where it prints a mapping. A network must be named for the project, use the `bridge` driver and set no `ipam`, and a service may join only those, without attachment options. A `build` may set only `context`, `dockerfile` and `args`. The context and the Dockerfile it uses, `Dockerfile` when none is named, relative to the context unless absolute, must lie under the work directory with every symlink followed, since the builder reads that file before any container runs; a built image must be named `<project>-...`, so a build never retags a production image.
- **The compose file itself.** `git archive` keeps a committed symlink, so before it reads `compose.yml` at all the check refuses it if it, or any directory between it and the extracted source, is a symbolic link, even one that points back into the tree, or if it is not a regular file under the extracted source. `-f` names that file and `--env-file` the rehearsal's own, so compose reads no other candidate file, such as a `.env`, before the build.
- **Other compose files.** Compose resolves `include` and `extends` before it prints the model, so the check reads `compose.yml` itself and refuses it if it contains `include`, `extends` or `env_file` anywhere, in any case, or a `\` or `!`, the only ways YAML spells a key without its letters (`"\x69nclude"` or a `!!binary` key), or if it is not UTF-8 text (YAML may be UTF-16 or UTF-32, where those letters are other bytes).

Each refusal names the service or volume and the key, as in `FAIL rehearsal: storage outside the throwaway project: service backup volumes_from: inherits another container's mounts`. A release that needs a key outside the list adds it to the lists at the top of `ops/deploy_rehearsal.py` with a test in `tests/test_deploy_rehearsal_python.py`, after judging whether it can reach the host or another stack. The allowlist judges the compose configuration, not the candidate's code: the candidate's containers still run as root in the isolated daemon with the work directory mounted writable, and it is the release you are about to deploy.

It prints one line per step and per table, then `PASS deploy rehearsal of <sha>: N tables compared, M migration(s) applied` and exits 0, or `FAIL ...: N problem(s); do not deploy` and exits 1. Output holds only table names, counts, states, exception types and SHAs, never a row, a log line or a secret; `restore.sh`, `migrate` and compose output is discarded. It also prints the production project's `docker compose ls` status on the host's Docker before and after, and fails if it changed. It never starts the host's Docker: when that is not reachable it fails.

A row count may only change on purpose. A table the migrations create is `new`; `django_migrations`, `django_content_type` and `auth_permission` may grow. Any other change, more rows or fewer, and any dropped table fails unless you name the table in `--expect-count-change` (separated by commas or spaces) because the release notes or `tests/test_migrate_populated.py` declare that change (for example #520 and #569 deleted alerts and chat). `reconcile_balances` fails the rehearsal when it finds more `mismatch` windows than `--known-mismatch-windows` (default 0). If production already shows mismatches on Settings → Data, fix them first or pass that count. The rehearsal's secrets are dummies, so encrypted fields such as SimpleFIN tokens stay sealed, and the sync schedules, the Agent Harness, local chat and notices are off: the restored copy never syncs, calls out or sends anything. A migration that must decrypt a field therefore fails here even though it would pass in production. Say so in its PR and deploy it with a verified backup and the rollback steps above.

On FAIL, do not deploy. A `migrate:` line means the app did not become healthy (it lists the exception types it logged), a `counts:` FAIL names the table, and the post-deploy lines are the check's own. Open an issue with the FAIL lines, which carry no financial data.

To prove the script without real data, build a synthetic dump with the #532 fixture builder and pass it as `--dump-path`, which is restored without a signed manifest. `0061_savings_goal_wishlist` is the newest state the builder can seed; migrating it to head deletes the alerts and chat that #520 and #569 remove, and its synthetic balances left 51 mismatch windows when #582 recorded the run (pass the count the run reports if it has changed):

```bash
pip install -r requirements-test.txt
bash scripts/build-synthetic-dump.sh .tmp/synthetic.dump 0061_savings_goal_wishlist
python3 ops/deploy_rehearsal.py --candidate HEAD --dump-path .tmp/synthetic.dump \
  --expect-count-change finance_alert,finance_aiconversation,finance_aiconversationmessage --known-mismatch-windows 51
```

`tests/test_deploy_rehearsal_python.py` imports the script and calls its functions directly, with a stand-in `docker` first on `PATH` for whole runs. It covers the project-name guard, the isolated daemon (a whole run through the post-deploy check and teardown in which no command for the candidate may reach the host's Docker or a host socket path, by argument or by environment, and a candidate whose `backup` hides in an inactive profile with a writable bind outside the work directory), refusing a same-named daemon, teardown failures, the root helper for a root-only nightly directory, the storage allowlist (a whole run per refused key that must stop before any build, `up`, `run` or `down`; `env_file`, outside Dockerfile and symlinked `compose.yml` cases with synthetic outside files through the real, daemon-free `docker compose config`; and the checked-in `compose.yml` through the same), the count comparison, the output and the stops before Docker without a daemon. It also holds the script's key lists and fixed output sentences against those of the retained `ops/deploy-rehearsal.ps1`. The rehearsal itself needs Docker, so CI does not run one.

`ops/deploy-rehearsal.ps1`, the script this one was ported from, and its tests remain in the tree under the #613 decision until an owner-confirmed real deploy; it is not the Linux procedure. Runner-script removal is tracked in [#790](https://github.com/dflippojr/financial-planner/issues/790).

## PostgreSQL 16 to 18 upgrade

A PostgreSQL major version cannot open an older major's data directory, so this upgrade moves the data with a dump and restore onto new volumes. Do it only with the owner present. It causes downtime, and the old volumes stay untouched for rollback.

From 18, the `postgres` image keeps its data in a versioned subdirectory, so `compose.yml` mounts the volume at `/var/lib/postgresql` instead of `/var/lib/postgresql/data`. If the 18 image is started on a volume that still holds 16 data, it refuses to start and restarts in a loop (`docker compose logs db` explains). It never starts an empty database in its place. The backup image moves to 18 with it: `pg_dump` 18 can dump a 16 server, but `pg_dump` 16 cannot dump an 18 server.

1. Record the starting point. Keep both files outside the checkout:

   ```bash
   Config='/path/to/financial-planner-config/production.env'
   Work='/path/to/financial-planner-config/pg18-upgrade'
   install -d -m 700 "$Work"
   git rev-parse HEAD > "$Work/revision-before.txt"
   sed -n -E '/^(POSTGRES|RECEIPTS)_VOLUME_NAME=/p' "$Config" > "$Work/volumes-before.txt"
   ```

   If `POSTGRES_VOLUME_NAME` or `RECEIPTS_VOLUME_NAME` is not set, the volume in use is the default from `compose.yml` (`financial-planner-postgres-data` or `financial-planner-receipts`).

2. Take and verify a backup while still on 16, using the commands under [Backups](#backups).

3. Fetch the approved revision and build its images. Building does not change the running containers:

   ```bash
   export GIT_SHA="$(git rev-parse HEAD)"
   docker compose --env-file "$Config" build --pull app backup background
   ```

4. Stop the app and workers, leaving PostgreSQL 16 running. Then take the cut-over dump with the new backup image, and record row counts. `--no-deps` keeps compose from recreating `db` with the 18 image:

   ```bash
   docker compose --env-file "$Config" stop app background backup
   docker compose --env-file "$Config" run --rm -T --no-deps backup /opt/financial-planner/backup.sh
   docker compose --env-file "$Config" run --rm -T --no-deps backup /opt/financial-planner/row-counts.sh > "$Work/row-counts-before.tsv"
   docker compose --env-file "$Config" stop db
   ```

   Note the `Backup completed: financial_planner_TIMESTAMP.dump` name as `$Dump`. `row-counts.sh` prints one line for each table: the table name and an exact row count, never row contents.

5. In `production.env`, set `POSTGRES_VOLUME_NAME` to a new name such as `financial-planner-postgres18-YYYYMMDD`. Set `RECEIPTS_VOLUME_NAME` to a new name such as `financial-planner-receipts-pg18-YYYYMMDD`. The receipts move too, so the old receipts volume still matches the old database for rollback. Do not delete or reuse the old volumes.

6. Start PostgreSQL 18 on the new volume, restore the dump, and compare row counts. `diff` should print nothing and exit 0:

   ```bash
   Dump='financial_planner_YYYYMMDDTHHMMSSZ.dump'
   docker compose --env-file "$Config" up -d db
   docker compose --env-file "$Config" run --rm -T backup /opt/financial-planner/restore.sh "/backups/nightly/$Dump"
   docker compose --env-file "$Config" run --rm -T backup /opt/financial-planner/row-counts.sh > "$Work/row-counts-after.tsv"
   diff -u "$Work/row-counts-before.tsv" "$Work/row-counts-after.tsv"
   ```

   If the counts differ, stop here and roll back. Do not start the app.

7. Start everything, then check health:

   ```bash
   docker compose --env-file "$Config" up -d
   docker compose --env-file "$Config" ps
   docker compose --env-file "$Config" exec db psql -U financial_planner -d financial_planner -tAc "select version()"
   curl --fail --silent --show-error https://BASEMENT-PC.MAGICDNS-NAME/health/
   ```

   `ps` should show `db` on `postgres:18-alpine`, with `app` and `db` healthy. If you changed `POSTGRES_USER` or `POSTGRES_DB`, use those values with `psql`. Sign in and spot-check recent transactions and a receipt. Run one manual backup on 18 (see [Backups](#backups)).

8. Keep the old 16 volumes until the owner explicitly confirms the upgrade. Deleting a volume is intentionally not part of this runbook.

### Rolling back to 16

Rollback points the stack back at the old volumes and runs the 16 image on them through the `ops/postgres16-rollback.yml` override. Anything written after the cut-over is not carried back. The app and backup images stay on the new revision; the 18 `pg_dump` still backs up a 16 server.

1. Stop everything: `docker compose --env-file "$Config" stop`.
2. In `production.env`, set `POSTGRES_VOLUME_NAME` and `RECEIPTS_VOLUME_NAME` back to the values in `$Work/volumes-before.txt`. If they were not set before, remove them again.
3. Start with the override, then verify:

   ```bash
   Rollback=(--env-file "$Config" -f compose.yml -f ops/postgres16-rollback.yml)
   docker compose "${Rollback[@]}" up -d
   docker compose "${Rollback[@]}" ps
   docker compose "${Rollback[@]}" run --rm -T backup /opt/financial-planner/row-counts.sh > "$Work/row-counts-rollback.tsv"
   diff -u "$Work/row-counts-before.tsv" "$Work/row-counts-rollback.tsv"
   curl --fail --silent --show-error https://BASEMENT-PC.MAGICDNS-NAME/health/
   ```

While rolled back, pass both `-f` files on every compose command. A command without the override tries the 18 image on the 16 volume, which only restart-loops. That failed start leaves an empty `18` directory in the old volume, which PostgreSQL 16 ignores. To go back to the full revision that ran before the upgrade instead, check out the commit in `revision-before.txt`, rebuild the images, and run `up -d` without the override.

## Stack memory measurement (#249, 2026-10-06)

Historical measurement with Docker version 29.8.1 (before the Linux-only host decision) using the same `docker stats --no-stream`
and `docker top <container> -o pid,rss,args` method as the issue. The baseline
was main at `d74bb50` (after #252 and #253); the updated image preloads Gunicorn
and runs one background process. Both used PostgreSQL 18 and two gthread workers with four
threads and a 660-second timeout. These are throwaway-stack measurements,
not a new measurement of the issue's 332.7 MiB production reference.

The isolated `fp-test-249-base2` and `fp-test-249-final` projects used scratch
checkouts, their own explicitly named PostgreSQL and receipt volumes, scratch
backup directories, and
`127.0.0.1:18249` and `127.0.0.1:18250`. **`-p` alone does not isolate this repository's volumes:**
also override `POSTGRES_VOLUME_NAME`, `RECEIPTS_VOLUME_NAME`, `BACKUP_DIR` and
`APP_PORT`. Never reuse production config or data for this exercise. Every
throwaway project was removed with `docker compose -p fp-test-NAME --env-file
test.env down -v` afterward.

The expanded case was regenerated directly with `random.seed(42)` and
`bulk_create`: 2 members, 1 household, 10 accounts, 36 months, 72,502 synthetic
transactions (68,222 visible to the importing member), about 85% categorized,
1,500 tagged, 12 budgets and 4 planned items. Both databases were seeded
identically, removing each measured import's batch before the idle measurement.
No real statement or provider schema was used.

After each restart, the stack idled for at least five minutes on its normal
schedule (including the regular health probes). The measured totals include
every stack container:

| Container | Before (MiB) | After (MiB) |
| --- | ---: | ---: |
| app | 153.50 | 126.40 |
| ai-jobs | 55.54 | removed |
| simplefin-sync | 50.45 | removed |
| background | — | 56.84 |
| db | 42.41 | 32.85 |
| backup | 0.36 | 0.39 |
| **Total** | **302.3** | **216.5** |

That is an **85.8 MiB (28.4%)** reduction on the regenerated dataset, meeting
the **250 MiB** idle target. PostgreSQL's cache varies between runs; the app
and background processes alone save 76.3 MiB. The measured worker RSS values
were approximately 97,300 KiB each before, versus 92,000 KiB each after, with
the shared preload also resident in the master. RSS counts shared pages in
each process; use the container stats for total memory rather than summing RSS.

A 500-row generic CSV was staged in the app's tmpfs and committed through an
actual HTTP request to Gunicorn, rather than executing the import in a separate
`manage.py shell` process. Repeated `docker stats --no-stream` samples recorded
an app peak of **730.3 MiB before and 686.3 MiB after**. Both imports added all
500 rows. The updated app's cgroup `memory.peak` was **771.3 MiB**, including
file cache that Docker's Linux stats subtract, with no OOM and a **1 GiB**
limit. The sampled peak can miss a shorter spike, so the cgroup high-water
mark informed the headroom decision. The suggested 512 MiB app limit was too
small for this case.

The merged background runner completed the scheduled SimpleFIN/alert pass,
answered a chat turn against a synthetic harness, and resumed a stale running
AI job's saved session after restart. The daily-pass cgroup peak was
**285.6 MiB**, so its limit is **512 MiB**, rather than the suggested 256 MiB.
For that daily-pass check, historical seed rows had historical `created_at`
dates; the freshly imported 500 rows remained recent. PostgreSQL is uncapped.
After a restart, `/health/` and `/sign-in/` returned 200, and `docker top`
showed a preloaded master plus two workers, and one Python background process.

Preloading and consolidation reduce idle overhead. Large requests can still
grow a worker's retained heap; their transfer, totals and recurring-detection
root causes remain separate performance work.

## Reviewing a dependency pull request

Dependabot opens version and security update PRs. There is no auto-merge; the owner approves every merge. Keep exact pins in `requirements.txt`. Dependabot edits the inputs, not the hashed locks, so the lint job fails until someone runs `bash scripts/lock.sh` on the branch and commits `requirements.lock` and `requirements-test.lock`. Treat `django-allauth` upgrades as needing the Google sign-in tests as well as the rest of the suite.

On the PR branch:

1. Run the SQLite suite (`python -m pytest tests -q`) and `bash scripts/test_postgres.sh` (the `PostgreSQL 18` workflow runs the same on the PR).
2. After merge, rebuild and deploy with the upgrade steps above (backup first, then `docker compose --env-file "$Config" build --pull` with `GIT_SHA` set and `up -d`, then the post-deploy check).

## Synthetic restore exercise record

On 2026-09-27, this procedure was exercised locally with Docker version 29.8.0, PostgreSQL 16, and only the committed `synthetic_demo` fixture. The app and database health checks passed; the fixture contained 3 synthetic transactions; a custom-format dump produced both nightly and forced weekly copies; the transactions were deleted (count 0); and `pg_restore` recovered the count to 3. The same dump was then restored into a second, fresh named volume, where the count was 3 and `/health/` returned HTTP 200. No real statement, credential, account number, or financial record was used or written to Git.

## PostgreSQL 16 to 18 upgrade drill record

On 2026-10-04, the upgrade and rollback runbook was exercised on the basement PC with Docker version 29.8.1. It ran in an isolated compose project (`-p fp-drill`) with its own volume names, loopback port, and scratch backup directory, so the production project and volumes were not touched. Only the committed `synthetic_demo` fixture and one invented receipt file were used.

- **Baseline:** the pre-change revision ran on PostgreSQL 16.15, held 3 synthetic transactions, and returned HTTP 200 from `/health/`.
- **Cut-over:** with the app and workers stopped, the new 18 backup image dumped the 16 server under `run --no-deps`, and the running 16 container was left in place. `row-counts.sh` recorded 66 tables.
- **Restore:** PostgreSQL 18.6 started on new database and receipts volumes. `restore.sh` restored the dump and the receipt, and every table's row count matched the baseline. Counts still matched after the app started and ran its migrations. All containers came up, `app` and `db` reported healthy, `/health/` returned HTTP 200, and a nightly backup on 18 succeeded.
- **Rollback:** a `db` start on the 16 volume without the override restart-looped with the image's old-data error and never initialized a database. With `ops/postgres16-rollback.yml`, the stack returned to 16.15 on the old volumes. Row counts matched the baseline, `/health/` returned HTTP 200, the receipt was intact, and the 18 backup image backed up the 16 server.

The drill's containers, volumes, and images were removed afterward.

## Optional alert email notices

Email notices are off per member by default. To offer them, set `SMTP_HOST`,
`SMTP_PORT` (default 587), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, and
`SMTP_TLS` (default true, STARTTLS) in the ignored `production.env`. Set
`ALERT_EMAIL_BASE_URL` to the app's full HTTPS Tailscale origin without a trailing
path (for example `https://planner.example.invalid`). Keep credentials out of Git.
The app and background container receive these settings through Compose.

With host, from address, or app origin unset, email controls are hidden and no
notices are sent. Members opt in and choose their address under Settings > Alerts;
changing that address requires recent authentication. Save first, then use
**Send a test** to check delivery. Disabling notices does not require reauthentication.

After a daily alert pass or sync, one plain-text notice per opted-in member lists
the count and kinds of unread visible alerts that have not been emailed, with a link to
`/alerts/`. It never includes alert titles, amounts, merchants, or account names.
Alerts raised between runs wait for the next pass. Successful delivery records a
timestamp so those alerts are not emailed again. Nested scheduled sync and daily
passes share one batch; overlapping runs serialize delivery per member. Notices
wait for database commit. Failed sends leave the inbox intact, log a generic message without the address or SMTP exception, and
remain pending for a later pass. SMTP has a ten-second timeout.

For development or tests, use Django's console or locmem email backend. Never
point a test suite at a real SMTP server.

## Optional ntfy push notices

ntfy pushes are off per member by default and are offered only when `NTFY_URL`
is set in `production.env`. Set it to the self-hosted ntfy server's origin
without a topic or trailing slash (for example `https://ntfy.example.invalid`).
The containers must be able to reach that address. Optional settings:

- `NTFY_TOKEN`: bearer token sent only in the `Authorization` header.
- `NTFY_TIMEOUT_SECONDS` (default 5): one attempt per push, no retries.
- `NTFY_TRANSPORT` (default `http`): `fake` keeps messages in memory. The test
  suite and disposable UI instances force `fake`; never set it in production.

Pushes link back to the app through `ALERT_EMAIL_BASE_URL`; without it they carry
no link. Keep the token out of Git. Recreate the app and background containers
after changing these values.

Give the app a write-only ntfy user rather than an admin token. With the server's
access control set to deny by default (`auth-default-access: deny-all`), run on the
ntfy host:

```sh
ntfy user add financial-planner
ntfy access financial-planner 'planner-*' write-only
ntfy token add financial-planner
```

Put the printed token in `NTFY_TOKEN`. Each member then picks a topic matching that
pattern (for example `planner-alex`) under Settings > Alerts and grants their own
phone's ntfy user read access to it (`ntfy access <phone-user> planner-alex read-only`).
Topics are 1-64 letters, digits, hyphens or underscores; changing one requires
recent authentication. Save first, then use **Send a test push**.

After a daily alert pass or sync, an opted-in member receives at most one push
listing unread, visible recurring price-change alerts that have not been pushed:
series name, old and new price, and a link to Recurring. A push names at most ten
changes and stays under ntfy's 4,096-byte text limit; the rest are counted and
named in the next run's push. The per-kind recurring price setting applies. Once a week, when the previous Monday-Sunday weekly digest
has any items, a second push gives its counts with a link to the digest. Pushes
never include account names, numbers or balances. A failed push is logged only as
`Alert ntfy delivery failed.`, without the token, topic or message, and never breaks
the alert run or the request; the alerts stay pending for a later pass.

## Transfer matching maintenance

Routine edits, imports, undo and sync refresh only affected transfer candidates.
To explicitly re-derive matching after maintenance, run `python manage.py
rebuild_transfer_pairs --username <member>` in the app environment, or use
`--all` for every member. This retains dismissed, undone and confirmed decisions
and applies the same scoring and revalidation rules as normal refreshes. Like
them, it brings back pairs the app itself un-paired whose rows match again
(#1067), never one a member undid. Of confirmed pairs that want one row, the one
confirmed or restored last holds it. A full
rebuild intentionally reads the selected member's complete visible active ledger;
run it outside busy periods. Changing the household matching window also performs
a full revalidation, since every historical candidate may change.

## Repairing refund links after earlier shares

The operator command `python manage.py repair_refund_links` repairs stale
refund links from earlier shares, including accounts shared before #619,
using current visibility after deploying the refund-sharing fix (#620). It
locks current memberships and all accounts in primary-key order in one atomic
transaction, so it can block ordinary ledger work. It applies the same refund
rule as sharing: delete a link only when every refund viewer always sees the
marked pair; otherwise drop it only for viewers who see both legs. Correction
history is unattributed and viewer-specific history stays private. Deleting a
`RefundLink` also deletes its associated `RefundLinkDrop` rows; retained links
keep their existing drops. Repeating the command changes no ledger rows or
correction history. Schema migration 0096 adds deleted-link provenance and
a nullable original identity on refund-link history; it performs no guessed
data backfill. The console prints a fixed success message and a count of
ambiguous historical refunds left as income; the protected operator journal records
start and outcome without account names, amounts or member identities. Set up
`OPERATOR_AUDIT_DIR` as described in [Audit trail](audit-trail.md).

Historical classification uses only surviving explicit facts: the latest
global linked-to-unlinked history and the original ID it names (the nullable
ID field, or the exact label `linked (original transaction #N)`). If that named
original is now an active marked pair leg or untracked transfer, the refund is
neutral. If it is archived, import-undone or deleted, it remains archive income.
Unnamed or conflicting identities, member-only history and other ambiguous
cases stay income. The printed ambiguous count is per refund, without amounts
or account names; ordinary old `linked`/`unlinked` labels name no original.
Record and investigate that count privately; a successful run does not prove
those unresolved rows are correct. Reversing 0096 removes the provenance table
and the new history ID column, preserving money and other history rows; it does
not undo a committed repair or reconstruct deleted links.

1. **Rehearse before the production maintenance window.** Restore a verified
   backup into an isolated copy with its own fresh database and receipts
   volumes. Use the isolation described in the [deploy rehearsal](#deploy-rehearsal):
   separate project, configuration and storage, with sync, AI and external
   notifications disabled. In that restored copy, record the pre-repair
   personal and household totals and refund-link state, then run
   `python manage.py repair_refund_links`. Validate the intended changes to
   totals, links, drops and correction history, including viewer-specific
   visibility. Record the resulting links, deleted-link provenance, drops and correction history, run
   the command a second time, and verify those records and totals are
   unchanged. The operator journal still records the second run. Keep the
   rehearsal results in protected operator notes outside the repository.
2. **Pause production writers, then take and verify the recovery dump.** Stop
   the app and background workers and any other import, sync or operator
   writers, leaving the database available for maintenance. After all writers
   are paused, take a fresh manual backup using [Backups](#backups), then
   verify that exact dump with `verify-restore.sh` as described in the
   [restore check](#weekly-restore-check). A readable `pg_restore --list`
   alone is insufficient. Before running the repair, record the dump's exact
   filename, capture time, signed manifest/digest and successful restore-check
   result in protected operator notes outside the checkout. Proceed only with
   this verified pre-repair dump available. Keep writers stopped through the
   repair, validation of its result and any recovery.
3. **Repair and validate before resuming writers.** Run
   `python manage.py repair_refund_links` in the deployed app environment
   using a dedicated maintenance process while the app and background workers
   remain stopped. Use read-only maintenance queries to compare the personal
   and household totals, links, drops and correction history with the
   pre-repair baseline and the expected changes established in rehearsal.
   The fixed success message alone does not validate the result. Record the
   validation outcome; resume writers only after accepting the result or
   completing and validating recovery.

**Interruption before commit:** the transaction rolls back when its database
connection closes. Confirm that rollback with writers still stopped, then
simply rerun the command and validate its result. Lost console output or a
disconnected terminal does not prove that the transaction failed to commit;
check the database state before choosing recovery.

**Incorrect committed repair:** keep writers stopped and restore the recorded,
verified pre-repair dump using [Restore into a fresh database volume](#restore-into-a-fresh-database-volume).
Keep the old volumes for investigation. In that procedure, defer restarting
the app and background workers until the restored result has been validated
with read-only maintenance queries. A rerun, application revert or migration
rollback cannot reconstruct deleted `RefundLink` rows or their deleted
`RefundLinkDrop` rows. Recovery requires the pre-repair restore; reversing
the additive provenance schema is not a data restore. Resume writers only after validating and
accepting the restored state.

## Reconciling balances

Each scheduled SimpleFIN sync is followed by a balance reconciliation in the `background` container. It compares the balance change the bank reported between consecutive balance entries with the transactions stored for those days, and raises an in-app alert to operators (`OPERATOR_USERNAMES`) when a period does not match. Operators see the counts, the last scheduled run and the mismatched periods with their amounts on Settings → Data, for accounts they can see. A manual balance entry, such as a statement's ending balance, is reconciled the same way.

After a CSV import, or to check by hand, run it in the app environment:

```bash
docker compose --env-file "$Config" exec -T app python manage.py reconcile_balances
docker compose --env-file "$Config" exec -T app python manage.py reconcile_balances --account 12 --since 2026-09-01
docker compose --env-file "$Config" exec -T app python manage.py reconcile_balances --json
```

It is read-only: it raises no alert and does not update the last-run time. It prints account IDs, dates and window states, never amounts or account names, and exits 1 when any period is a `mismatch`. States are `ok`, `ok-late` (the next period undoes the difference exactly, which is pending or posting-date skew), `mismatch`, and `insufficient` (some day in the period has no active import, so the transactions cannot be complete). `--json` prints one object: `version`, `accounts`, `counts` per state, and `windows`, each with `account`, `start` (exclusive), `end` and `state`. Fix a mismatch in the app, for example by undoing a duplicated import; the command never changes data.

## Monthly reconciliation

Once a month, after the new statements are imported, bring every account under the two independent checks:

1. **Enter each statement's ending balance.** On Accounts, open the row menu of every account that has no SimpleFIN link and choose **Record balance**. Use the statement's closing date as the date and its ending balance as the amount; for a credit card or loan, enter the amount owed. Each one is stored as a `manual` balance entry. This takes about two minutes and gives [reconciliation](#reconciling-balances) a second balance entry to compare the month's transactions against.
2. **Run `reconcile_balances`** as shown above. Fix each `mismatch` in the app, usually a missing or duplicated import, and run it again.
3. **Compare the cash-flow view with your spreadsheet** while you still keep one, as below.

### Comparing with your spreadsheet

Export the sheet's month totals to a CSV and keep it outside this repository. `compare_ledger` reads it, compares each ended month's income and spending in your cash-flow accounts with it exactly to the cent, and stores nothing. Pipe the file in so it never lands in the container:

```bash
docker compose --env-file "$Config" exec -T app python manage.py compare_ledger --sheet - --username you < /path/to/private/month-totals.csv
```

Output is a month label and a state per month plus counts, never an amount, a description or an account name, so it is safe to paste:

```text
2026-02 differs
2026-04 excepted
6 month(s) compared: 3 match, 1 differs, 1 excepted, 1 open.
```

`match` means income and spending are both identical to the cent. `differs` means either is not; open the month in the app's Transactions view to find the transactions. `open` is a month that has not ended, which is not judged. Add `--json` for `version`, `counts` and a `months` list. The command exits 1 when any month differs.

**Known timing differences.** If your sheet books a transaction in a different month than the bank posted it, name the month with `--known-timing 2026-04` (repeatable). It then reports `excepted` instead of `differs` when it differs, and still reports `match` if it happens to match. Keep your list of excepted months and the reason for each in your own notes, not in the repository.

**Column mapping.** The sheet needs one row per month with a month, an income and a spending column. By default the command uses the mapping saved on the Sheet comparison page, or else the headers `Month`, `Income` and `Spending`. Override any of them with `--month-column`, `--income-column`, `--spending-column` and `--spending-sign signed|unsigned`. A synthetic example that works with the defaults:

```csv
Month,Income,Spending
2026-01,1000.00,400.00
2026-02,1100.00,500.00
```

The same months with a signed spending column and other headers:

```csv
When,In,Out
2026-01,1000.00,-400.00
2026-02,1100.00,-500.00
```

```bash
... compare_ledger --sheet - --username you --month-column When --income-column In --spending-column Out --spending-sign signed
```

Months may be written `2026-01`, `01/2026`, `Jan 2026` or `January 2026`; money may carry `$`, commas or parentheses for a negative. Use `--account <id>` to compare one account, such as your checking account, instead of all of them. Remove the command once you retire the sheet.

## Checking stored dates

Transaction and balance dates must fall between 1900-01-01 and a year past
today (#308). Rows stored before that check may sit outside the window. Run
`python manage.py check_activity_dates` in the app environment to list them. It
is read-only and prints counts and row IDs, never amounts, descriptions or
account names. A member who can edit a listed row can correct its date in the app.

The SimpleFIN client connects only to public internet addresses and does not
use proxy settings from the environment. A setup token or Access URL whose host
resolves to a loopback, private, link-local or shared (100.64.0.0/10) address is refused.
