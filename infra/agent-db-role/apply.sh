#!/usr/bin/env bash
# Server-side: give the CLI agent workers their own restricted Postgres role (role.sql).
# docs/runbooks/db-roles.md "Agent-worker role". Run from the deployed checkout:
#
#   bash infra/agent-db-role/apply.sh            # backup, role, password, pgbouncer, verify, .env
#   bash infra/agent-db-role/apply.sh sync       # after aibroker-pgbouncer was RECREATED
#   bash infra/agent-db-role/apply.sh rollback   # workers go back to the owner role
#   bash infra/agent-db-role/apply.sh drop       # after rollback + worker recreate: remove the role
#
# The password is generated here and travels only through shell variables, builtins and pipes:
# never in argv, output or the shell history. Postgres receives a SCRAM verifier, not the
# password. It is stored in .env (inside AGENT_DATABASE_URL) and in pgbouncer's userlist.
#
# Rollback: `rollback` removes AGENT_DATABASE_URL from .env; recreate the workers with the
# printed command and they connect as before. Database objects may stay; `drop` removes them.
set +x            # never trace: the password passes through variables
set -euo pipefail
umask 077

ROLE=aibroker_agent
VAR=AGENT_DATABASE_URL
PG=aibroker-postgres
BOUNCER=aibroker-pgbouncer
API=aibroker-api
WORKERS="aibroker-agent-worker aibroker-agent-worker-claude2 aibroker-agent-worker-codex aibroker-agent-git"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${AIBROKER_DEPLOY_DIR:-$(cd "$HERE/../.." && pwd)}"
ENV_FILE="$REPO/.env"
PW=""
TMP=""
trap '[ -z "$TMP" ] || rm -f "$TMP"' EXIT   # a half-written .env copy holds secrets

die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "--- $*"; }

psql_owner() {   # SQL on stdin, as the superuser owner inside the postgres container
    docker exec -i "$PG" psql -X -q -U aibroker -d aibroker -v ON_ERROR_STOP=1 "$@"
}

psql_role() {    # $1 = SQL, as the role THROUGH pgbouncer; the password goes on stdin
    printf '%s\n' "$PW" | docker exec -i "$PG" sh -c \
        'IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -X -h pgbouncer -p 6432 -U "$0" -d aibroker -tA -v ON_ERROR_STOP=1 -c "$1"' \
        "$ROLE" "$1"
}

preflight() {
    [ -f "$ENV_FILE" ] || die "$ENV_FILE not found"
    for c in "$PG" "$BOUNCER" "$API"; do
        [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = "true" ] || die "$c is not running"
    done
}

password_from_env() {   # sets PW when .env already carries the role's URL (re-run, sync)
    PW="$(sed -n "s|^$VAR=postgresql+asyncpg://$ROLE:\([0-9a-f]\{32,\}\)@.*|\1|p" "$ENV_FILE" | tail -n 1)"
    if [ -z "$PW" ] && grep -q "^$VAR=" "$ENV_FILE"; then
        die "$VAR is set in $ENV_FILE but was not written by this script; remove that line first"
    fi
}

# Replace (or with an empty PW remove) the role's line in pgbouncer's auth_file, then reload.
# pgbouncer keeps running: no restart, no recreate, so its agent_db network stays attached.
bouncer_userlist() {
    { if [ -n "$PW" ]; then printf '"%s" "%s"\n' "$ROLE" "$PW"; fi; } | docker exec -i "$BOUNCER" sh -c '
        set -eu
        umask 077
        file=$(sed -n "s/^auth_file *= *//p" /etc/pgbouncer/pgbouncer.ini)
        [ -f "$file" ] || { echo "pgbouncer auth_file not found" >&2; exit 1; }
        new=$(mktemp)
        { grep -v "^\"$0\" " "$file" || true; cat; } > "$new"
        cat "$new" > "$file"
        rm -f "$new"' "$ROLE"
    docker kill --signal HUP "$BOUNCER" >/dev/null
}

verify() {
    local got="" leaked="" i
    for i in 1 2 3 4 5; do
        got="$(psql_role 'SELECT current_user' 2>/dev/null)" && break
        sleep 2
    done
    [ "$got" = "$ROLE" ] || die "cannot connect through pgbouncer as $ROLE (attempts: $i)"
    psql_role 'SELECT (SELECT count(*) FROM deep_jobs WHERE false), (SELECT count(*) FROM projects)' >/dev/null \
        || die "$ROLE cannot read what it needs"
    leaked="$(psql_role 'SELECT count(project_key_hash) FROM projects')" || die "masked view check failed"
    [ "$leaked" = "0" ] || die "$ROLE can read project key hashes"
    if psql_role 'SELECT count(*) FROM api_keys' >/dev/null 2>&1; then die "$ROLE can read api_keys"; fi
    if psql_role 'SELECT count(*) FROM public.projects' >/dev/null 2>&1; then die "$ROLE can read public.projects"; fi
    echo "verified: connected as $ROLE through pgbouncer; api_keys and public.projects refused"
}

# Rewrite .env with or without the variable, keeping its mode and owner. Prints only the name.
write_env() {   # $1 = set | unset
    TMP="$(mktemp "$ENV_FILE.bak-tmp.XXXXXX")"    # .env.bak* is git-ignored
    {
        grep -v "^$VAR=" "$ENV_FILE" || true
        if [ "$1" = set ]; then
            printf '%s=postgresql+asyncpg://%s:%s@pgbouncer:6432/aibroker\n' "$VAR" "$ROLE" "$PW"
        fi
    } > "$TMP"
    chmod --reference="$ENV_FILE" "$TMP"
    chown --reference="$ENV_FILE" "$TMP"
    mv "$TMP" "$ENV_FILE"
    TMP=""
    echo "$1: $VAR in $ENV_FILE"
}

next_step() {
    local running
    running="$(cd "$REPO" && docker compose --profile agent ps --status running --services \
               | grep '^agent-' | tr '\n' ' ' || true)"
    if [ -n "$running" ]; then
        echo "NEXT (workers change only when recreated; they drain first):"
        echo "  cd $REPO && docker compose --profile agent up -d --no-deps $running"
    else
        echo "no agent worker is running; the next start picks up $ENV_FILE"
    fi
}

check_network() {
    docker network inspect -f '{{range .Containers}}{{.Name}} {{end}}' aibroker_agent_db 2>/dev/null \
        | grep -qw "$BOUNCER" \
        || echo "WARNING: $BOUNCER is not attached to aibroker_agent_db (docs/agent-runs.md): workers cannot reach it"
}

apply() {
    preflight
    grep -q "$VAR" "$REPO/docker-compose.yml" || die "deploy first: docker-compose.yml does not read $VAR"
    [ "$(docker exec "$BOUNCER" sed -n 's/^auth_type *= *//p' /etc/pgbouncer/pgbouncer.ini)" = "plain" ] \
        || die "pgbouncer auth_type is not plain; this script only handles plain"
    [ "$(echo 'SELECT rolsuper FROM pg_roles WHERE rolname = current_user' | psql_owner -tA)" = "t" ] \
        || die "role aibroker is not a superuser"
    password_from_env

    say "backup"
    # The host's single guarded NAS runner verifies the stream, SHA256 and
    # pg_restore --list before publishing COMPLETE. A single project argument
    # always takes a fresh snapshot; unlike "all", it never skips today's copy.
    # Do not fall back to a local directory if the mount or backup is unavailable.
    command -v vera-nas-backup-ready >/dev/null || die "NAS backup guard is not installed"
    command -v vera-direct-nas-backup >/dev/null || die "direct NAS backup runner is not installed"
    vera-nas-backup-ready || die "NAS backup mount is unavailable"
    local backup_result
    backup_result=$(vera-direct-nas-backup aibroker) || die "fresh direct NAS backup failed"
    if ! grep -Eq '^COMPLETE project=aibroker path=/mnt/vera-nas-backup/contabo-direct/aibroker/contabo-[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{6} size=[1-9][0-9]* sha256=[0-9a-f]{64}$' <<< "$backup_result"; then
        die "direct NAS runner did not publish a verified COMPLETE"
    fi
    echo "backup: $backup_result"

    say "role and grants"
    psql_owner < "$HERE/role.sql"

    say "password"
    if [ -z "$PW" ]; then PW="$(openssl rand -hex 32)"; else echo "keeping the password already in $ENV_FILE"; fi
    local verifier
    verifier="$(printf '%s\n' "$PW" | docker exec -i "$API" python -c "$(cat "$HERE/scram_verifier.py")")"
    case "$verifier" in SCRAM-SHA-256\$*) ;; *) die "could not build the SCRAM verifier" ;; esac
    printf "ALTER ROLE %s PASSWORD '%s';\n" "$ROLE" "$verifier" | psql_owner

    say "pgbouncer"
    bouncer_userlist
    say "verify"
    verify
    say ".env"
    write_env set      # only after the login works: a failed run leaves the workers untouched
    check_network
    next_step
}

sync_bouncer() {
    preflight
    password_from_env
    [ -n "$PW" ] || die "$VAR is not in $ENV_FILE: nothing to sync"
    bouncer_userlist
    verify
    check_network
}

rollback() {
    [ -f "$ENV_FILE" ] || die "$ENV_FILE not found"
    # that file has no fallback URL: every `docker compose` call would fail without the variable
    if grep -q '^COMPOSE_FILE=.*executor-claude' "$ENV_FILE"; then
        die "the Claude executor needs this role: turn it off first (docs/agent-runs.md, Claude executor, Rollback)"
    fi
    write_env unset
    next_step
}

drop_role() {
    preflight
    if grep -q "^$VAR=" "$ENV_FILE"; then die "run rollback first: $VAR is still in $ENV_FILE"; fi
    for c in $WORKERS; do
        if docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$c" 2>/dev/null \
                | grep -q "://$ROLE:"; then
            die "$c was created with the role: recreate or remove that container first"
        fi
    done
    psql_owner < "$HERE/drop.sql"
    PW=""
    bouncer_userlist
    echo "dropped $ROLE, its schema, the deep_jobs row security and its pgbouncer entry"
}

case "${1:-apply}" in
    apply) apply ;;
    sync) sync_bouncer ;;
    rollback) rollback ;;
    drop) drop_role ;;
    *) die "usage: apply.sh [apply|sync|rollback|drop]" ;;
esac
