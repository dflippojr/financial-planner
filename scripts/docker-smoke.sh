#!/usr/bin/env bash
# Docker smoke test: build the production images, start all four long-running
# compose services (db, app, backup, background, which waits for the one-shot
# config-check) on dummy values and a throwaway database, and fail if any of
# them is not what a deploy needs.
#
#   1. app reports healthy and /sign-in/ answers 200, and the stylesheet it
#      links has rules for the classes finance/templatetags/ui.py writes (#953);
#   2. backup and background stay running with RestartCount 0 for SOAK_SECONDS
#      after app is healthy, checked again once the time is up;
#   3. no container logs a Python traceback in that window;
#   4. the documented manual backup command produces a dump that
#      ops/backup/verify-restore.sh restores into a scratch database;
#   5. `docker compose up -d` with a SIMPLEFIN_SYNC_CRON the schedule parser
#      rejects must fail in the one-shot config-check service with a message
#      naming the variable, never start background (so no restart loop), leave
#      backup running with no restarts, and leave app healthy with /health/
#      naming the variable, all from that one `up` (#560). The verdict is the
#      pytest file tests/docker_smoke_invalid_cron.py, run in a one-off
#      python:3.15-slim container that installs requirements-test.lock, so the
#      app image carries no test tools (#758).
#
# It builds only the services docs/deployment.md builds, so config-check must
# come from background's image, as it does on an upgrade.
#
# Called by .github/workflows/docker-smoke.yml. Dummy values only: credentials
# are generated for each run, no real paths, nothing is pushed. A local run is possible, but it is a
# disposable stack under its own project, volumes and ports; it refuses to run
# as the production project, ignores exported compose settings, and stops
# before starting anything if compose resolves a volume or writable bind mount
# outside the throwaway project.
#
# Usage: bash scripts/docker-smoke.sh
# tests/test_docker_smoke.py sources it to drive the checks against stubs.
set -euo pipefail

soak_seconds="${SOAK_SECONDS:-90}"
poll_seconds="${SOAK_POLL_SECONDS:-5}"
# How long background is watched for a restart after an invalid schedule.
refuse_seconds="${REFUSE_SECONDS:-30}"
services="db app backup background"
# What every documented build in docs/deployment.md names; config-check has no
# build of its own and runs background's image.
built_services="app backup background"
repo_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# Compose lets the shell environment override --env-file, so an exported
# production setting (POSTGRES_VOLUME_NAME, RECEIPTS_VOLUME_NAME, BACKUP_DIR,
# OFFSITE_*, COMPOSE_FILE) would point the throwaway project at real storage,
# and `down --volumes` would delete it. Only these reach docker; every compose
# value comes from the env file, and -f skips any compose.override.yml.
docker_env_names="PATH HOME XDG_RUNTIME_DIR DOCKER_HOST DOCKER_CONTEXT DOCKER_CONFIG DOCKER_CERT_PATH DOCKER_TLS_VERIFY"

compose() {
  local name keep=()
  for name in $docker_env_names; do
    if [ -n "${!name+set}" ]; then
      keep+=("$name=${!name}")
    fi
  done
  env -i "${keep[@]}" docker compose -p "$COMPOSE_PROJECT_NAME" -f "$repo_dir/compose.yml" \
    --env-file "$env_file" "$@"
}

group() { echo "::group::$*"; }
endgroup() { echo "::endgroup::"; }

fail() {
  echo "::error::$*" >&2
  exit 1
}

# "<status> <restart count>" of the service's container, or "absent 0".
container_state() {
  local id
  id=$(compose ps --all -q "$1")
  if [ -z "$id" ]; then
    echo "absent 0"
    return
  fi
  docker inspect --format '{{.State.Status}} {{.RestartCount}}' "$id"
}

assert_running_without_restarts() {
  local service state
  for service in "$@"; do
    state=$(container_state "$service")
    [ "$state" = "running 0" ] || fail "$service is '$state' (status, restart count), expected 'running 0'"
  done
}

# Check the services every poll_seconds and once more after soak_seconds, so a
# restart in the last interval still fails the smoke.
soak() {
  local deadline=$((SECONDS + soak_seconds))
  while :; do
    assert_running_without_restarts "$@"
    [ "$SECONDS" -lt "$deadline" ] || return 0
    sleep "$poll_seconds"
  done
}

# Fail unless compose resolves every named volume into this project and every
# writable bind mount under work_dir, so neither the run nor the cleanup's
# `down --volumes` can reach another stack's storage.
assert_disposable_storage() {
  local config
  config=$(compose config --format json) || fail "docker compose config failed"
  python3 -I - "$COMPOSE_PROJECT_NAME" "$work_dir" "$config" <<'PYTHON' ||
import json
import sys

project, work_dir, config = sys.argv[1], sys.argv[2].rstrip("/") + "/", json.loads(sys.argv[3])
problems = [
    f"volume {key} is named {spec.get('name')}"
    for key, spec in config.get("volumes", {}).items()
    if not str(spec.get("name", "")).startswith((project + "-", project + "_"))
]
for service, spec in config.get("services", {}).items():
    for mount in spec.get("volumes", []):
        source = str(mount.get("source", ""))
        if mount.get("type") == "bind" and not mount.get("read_only") and not (source + "/").startswith(work_dir):
            problems.append(f"{service} mounts {source} writable")
for problem in problems:
    print(problem, file=sys.stderr)
sys.exit(1 if problems else 0)
PYTHON
    fail "compose resolves storage outside the throwaway $COMPOSE_PROJECT_NAME project (listed above)"
}

# app's health status: healthy, unhealthy, starting, none or absent.
container_health() {
  local id
  id=$(compose ps --all -q "$1")
  if [ -z "$id" ]; then
    echo absent
    return
  fi
  docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id"
}

# Wait up to $2 seconds for the container that already exists for service $1
# to report healthy. It never starts or creates one, so it sees what the last
# `up` left. Prints healthy, the health it last saw on a running container, or
# the status of a container that is not running (absent, created, exited...).
await_existing_healthy() {
  local deadline=$((SECONDS + $2)) state health=none
  while :; do
    state=$(container_state "$1")
    case $state in
      running\ *) health=$(container_health "$1") ;;
      *) echo "${state% *}"; return ;;
    esac
    if [ "$health" = healthy ] || [ "$SECONDS" -ge "$deadline" ]; then
      echo "$health"
      return
    fi
    sleep "$poll_seconds"
  done
}

# Start the stack the way an operator does, with SIMPLEFIN_SYNC_CRON set to
# $1, and watch background for refuse_seconds. Prints one word: crash-loop
# (Docker restarted it), started (it is still running), or refused (never
# restarted and not running). Records the rest of the case in directory $2:
# up's exit code and output with every service's logs, config-check's logs,
# app's health once it has had time to start, the /health/ body, and backup's
# state. After that one `up`, nothing here starts or creates a container.
invalid_cron_outcome() {
  local schedule=$1 case_dir=$2 deadline state up_exit=0 cron_env=$work_dir/invalid-cron.env
  # The operator's edit: the smoke env file with only the schedule changed.
  # Every compose call in here, container_state's included, uses it.
  { grep -v '^SIMPLEFIN_SYNC_CRON=' "$env_file"; printf "SIMPLEFIN_SYNC_CRON='%s'\n" "$schedule"; } > "$cron_env"
  local env_file=$cron_env
  # config-check refuses the schedule, so up fails; the smoke carries on.
  compose up -d > "$case_dir/log" 2>&1 || up_exit=$?
  echo "$up_exit" > "$case_dir/up-exit"
  deadline=$((SECONDS + refuse_seconds))
  while :; do
    state=$(container_state background)
    case $state in
      restarting\ *|*\ [1-9]*) break ;;
    esac
    [ "$SECONDS" -lt "$deadline" ] || break
    sleep "$poll_seconds"
  done
  # app does not depend on config-check, so the operator's one `up` must have
  # left it running and healthy; another `up` here could repair it first.
  await_existing_healthy app 240 > "$case_dir/app-health"
  curl -s -H 'Host: smoke.example.test' -H 'X-Forwarded-Proto: https' \
    "http://127.0.0.1:$app_port/health/" > "$case_dir/health" || true
  container_state backup > "$case_dir/backup-state"
  compose logs --no-color config-check > "$case_dir/config-check-log" 2>&1 || true
  compose logs --no-color >> "$case_dir/log" 2>&1 || true
  case $state in
    restarting\ *|*\ [1-9]*) echo crash-loop ;;
    running\ 0) echo started ;;
    *) echo refused ;;
  esac
}

# Run tests/docker_smoke_invalid_cron.py on the recorded cases in a one-off
# python:3.15-slim container with no database and no compose project. The
# production image has no pytest (#758), so the container installs the hashed
# requirements-test.lock first, then runs the verdict.
judge_invalid_cron() {
  chmod -R a+rX "$work_dir/invalid-cron"
  docker run --rm \
    -v "$repo_dir/requirements-test.lock:/smoke/requirements-test.lock:ro" \
    -v "$repo_dir/tests/docker_smoke_invalid_cron.py:/smoke/invalid_cron.py:ro" \
    -v "$work_dir/invalid-cron:/smoke/invalid-cron:ro" \
    python:3.15-slim sh -c 'python -m pip install --quiet --no-cache-dir --root-user-action=ignore --require-hashes --only-binary :all: -r /smoke/requirements-test.lock && exec python -B -m pytest -p no:django -p no:cacheprovider --noconftest -c /dev/null --rootdir /smoke -rxX /smoke/invalid_cron.py'
}

# Try each schedule in $@, record its case for the pytest verdict, and fail
# unless the verdict passes.
expect_invalid_cron_refused() {
  local schedule case_dir outcome number=0
  for schedule in "$@"; do
    number=$((number + 1))
    case_dir=$work_dir/invalid-cron/$number
    mkdir -p "$case_dir"
    printf '%s\n' "$schedule" > "$case_dir/schedule"
    outcome=$(invalid_cron_outcome "$schedule" "$case_dir")
    echo "$outcome" > "$case_dir/outcome"
    echo "SIMPLEFIN_SYNC_CRON='$schedule' -> up exit $(cat "$case_dir/up-exit"), background $outcome ($(container_state background)), app $(cat "$case_dir/app-health"), backup $(cat "$case_dir/backup-state")"
    grep -h 'SIMPLEFIN_SYNC_CRON' "$case_dir/config-check-log" "$case_dir/health" || true
  done
  judge_invalid_cron 2>&1 || fail "the invalid SIMPLEFIN_SYNC_CRON check failed (pytest output above)"
}

# Fail unless the config-check container ran the image background runs, by
# name and revision, so building background is enough to update the check.
expect_shared_check_image() {
  local check background
  check=$(docker inspect --format '{{.Config.Image}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$(compose ps --all -q config-check)")
  background=$(docker inspect --format '{{.Config.Image}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$(compose ps --all -q background)")
  echo "config-check: $check; background: $background"
  [ "$check" = "$background" ] || fail "config-check ran '$check', not background's image '$background'"
}

# Classes finance/templatetags/ui.py writes into pages: the money colours and
# the invalid-field borders. Tailwind emits a rule only for a class it finds in
# its sources, so a source the image's css stage leaves out drops these rules
# without an error (#953).
stylesheet_classes="amount-in amount-out input-error select-error textarea-error file-input-primary file-input-error"

# Print the path of the stylesheet that the page on stdin links to, or nothing.
# It succeeds either way, so the caller's message, not errexit, reports a page
# without one.
stylesheet_href() {
  sed -n 's|.*href="\([^"]*/dist/app[^"]*\.css\)".*|\1|p' | head -n 1
}

# Fail unless the CSS file $1 holds a rule for each class named after it. A
# class matches only as a whole name, so .amount-in-x does not count.
assert_stylesheet_classes() {
  local css=$1 name missing=()
  shift
  for name in "$@"; do
    grep -Eq "\.${name}([^A-Za-z0-9_-]|\$)" "$css" || missing+=(".$name")
  done
  [[ "${#missing[@]}" -eq 0 ]] || fail "the served stylesheet has no rule for ${missing[*]}"
}

# Fetch the stylesheet the sign-in page links to, as a browser would, and fail
# unless it holds a rule for every class in stylesheet_classes.
expect_served_stylesheet() {
  local page href css=$work_dir/served-app.css
  page=$(curl -sfL -H 'Host: smoke.example.test' -H 'X-Forwarded-Proto: https' \
    "http://127.0.0.1:$app_port/sign-in/") || fail "could not fetch /sign-in/ to find its stylesheet"
  href=$(stylesheet_href <<< "$page")
  [[ -n "$href" ]] || fail "/sign-in/ links no dist/app.css stylesheet"
  curl -sf -o "$css" -H 'Host: smoke.example.test' -H 'X-Forwarded-Proto: https' \
    "http://127.0.0.1:$app_port$href" || fail "could not fetch the stylesheet $href"
  echo "$href: $(wc -c < "$css") bytes"
  # shellcheck disable=SC2086 # stylesheet_classes is a fixed list of class names, split on purpose
  assert_stylesheet_classes "$css" $stylesheet_classes
  echo "rules for .${stylesheet_classes// / .}"
}

if [ "${BASH_SOURCE[0]}" != "$0" ]; then
  return 0
fi

cd "$(dirname "$0")/.."

export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-fp-smoke}"
app_port="${APP_PORT:-8000}"

# The production project is named financial-planner and its volumes default to
# financial-planner-*; the dummy env below overrides both.
if [ "$COMPOSE_PROJECT_NAME" = "financial-planner" ]; then
  echo "Refusing to run against the production compose project" >&2
  exit 2
fi

work_dir=$(mktemp -d)
backup_dir="$work_dir/backups"
env_file="$work_dir/smoke.env"
mkdir -p "$backup_dir"

# Fresh throwaway credentials each run, written only to the env file and never
# printed. Hex needs no quoting and holds no $ for compose to interpolate. The
# encryption key must be a Fernet key: 32 random bytes in urlsafe base64. The
# invalid-cron cases copy this env file, so the whole run shares one password.
postgres_password=$(python3 -I -c 'import secrets; print(secrets.token_hex(32))')
django_secret_key=$(python3 -I -c 'import secrets; print(secrets.token_hex(32))')
field_encryption_key=$(python3 -I -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')

cat > "$env_file" <<ENV
POSTGRES_PASSWORD=$postgres_password
DJANGO_SECRET_KEY=$django_secret_key
DJANGO_ALLOWED_HOSTS=smoke.example.test
DJANGO_CSRF_TRUSTED_ORIGINS=https://smoke.example.test
FIELD_ENCRYPTION_KEY=$field_encryption_key
BACKUP_DIR=$backup_dir
APP_PORT=$app_port
POSTGRES_VOLUME_NAME=${COMPOSE_PROJECT_NAME}-postgres-data
RECEIPTS_VOLUME_NAME=${COMPOSE_PROJECT_NAME}-receipts
SIMPLEFIN_SYNC_CRON='30 6 * * 1-5'
BACKUP_CRON='30 3 * * *'
ENV

echo "== Storage stays inside the $COMPOSE_PROJECT_NAME project"
assert_disposable_storage
echo "volumes ${COMPOSE_PROJECT_NAME}-*, writable bind mounts under $work_dir"

# Installed only once the storage check passed: `down --volumes` deletes what
# compose resolves, and nothing was started before this point.
cleanup() {
  code=$?
  if [ "$code" -ne 0 ]; then
    echo "== Smoke failed (exit $code); container state and logs follow"
    compose ps --all || true
    compose logs --no-color --tail 200 || true
  fi
  compose down --volumes --remove-orphans || true
  exit "$code"
}
trap cleanup EXIT

group "Build the production images"
# shellcheck disable=SC2086 # built_services is a fixed list of service names, split on purpose
compose build $built_services
endgroup

group "Backup cron grammar matches the image's real BusyBox parser"
# Generate the standard masks with the actual production parser in the app's
# image (Django is installed there), then compare in the backup image. Neither
# one-off starts dependencies or requires additional installed test packages.
compose run --rm --no-deps -T \
  -v "$repo_dir/tests/backup_cron_cases.py:/contract/backup_cron_cases.py:ro" \
  -v "$repo_dir/tests/backup_cron_standard.py:/contract/backup_cron_standard.py:ro" \
  --entrypoint python background -B /contract/backup_cron_standard.py > "$work_dir/backup-cron-standard.json"
chmod a+r "$work_dir/backup-cron-standard.json"
compose run --rm --no-deps -T --user 0:0 \
  -v "$repo_dir/tests/backup_cron_cases.py:/contract/backup_cron_cases.py:ro" \
  -v "$repo_dir/tests/backup_cron_contract.py:/contract/backup_cron_contract.py:ro" \
  -v "$repo_dir/tests/backup_cron_day_model.py:/contract/backup_cron_day_model.py:ro" \
  -v "$work_dir/backup-cron-standard.json:/contract/standard.json:ro" \
  -e STANDARD_CRON_MASKS_PATH=/contract/standard.json \
  --entrypoint python3 backup -B /contract/backup_cron_contract.py
endgroup

group "Start all four services and wait for app to report healthy"
# background disables its healthcheck, which makes `up --wait` fail on it
# ("has no healthcheck configured"), so only db and app are waited on. The
# soak below is what proves backup and background stay up.
compose up -d --wait --wait-timeout 240 db app
compose up -d backup background
compose ps
endgroup

echo "== config-check ran background's image"
expect_shared_check_image

echo "== GET /sign-in/"
# The Host and X-Forwarded-Proto headers stand in for Tailscale Serve. An empty
# database redirects /sign-in/ to the first-run /setup/ page.
status=$(curl -sL -o /dev/null -w '%{http_code}' \
  -H 'Host: smoke.example.test' -H 'X-Forwarded-Proto: https' \
  "http://127.0.0.1:$app_port/sign-in/")
echo "GET /sign-in/ -> $status"
[ "$status" = 200 ] || fail "/sign-in/ returned $status, expected 200"

echo "== The served stylesheet styles the classes the template tags write"
expect_served_stylesheet

echo "== backup and background stay running with no restarts for ${soak_seconds}s"
soak app backup background
for service in $services; do
  printf '%-12s %s\n' "$service" "$(docker inspect --format 'status={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} RestartCount={{.RestartCount}}' "$(compose ps -q "$service")")"
done

echo "== No Python traceback in any container's logs"
# shellcheck disable=SC2086 # services is a fixed list of service names, split on purpose
logs=$(compose logs --no-color $services)
if grep -n 'Traceback (most recent call last)' <<< "$logs"; then
  fail "a container logged a Python traceback"
fi
echo "none"

group "Manual backup, then restore it into a scratch database"
compose run --rm -T backup /opt/financial-planner/backup.sh
dump=$(compose run --rm -T backup sh -c 'ls -1t /backups/nightly/financial_planner_*.dump | head -n 1' | tr -d '\r')
[ -n "$dump" ] || fail "the manual backup produced no dump under /backups/nightly"
echo "dump: $dump"
compose run --rm -T backup /opt/financial-planner/verify-restore.sh "$dump" | tee "$work_dir/restore.out"
grep -q '^Restore check passed' "$work_dir/restore.out" || fail "verify-restore.sh did not report a pass"
endgroup

group "compose up refuses an invalid SIMPLEFIN_SYNC_CRON"
# The operator's `up -d` with the normal services and restart policy, not a
# one-off container: what matters is what Docker does with the refusal.
expect_invalid_cron_refused '30 6 * * MON-FRI' '60 6 * * *'
endgroup

echo "== Docker smoke passed"
