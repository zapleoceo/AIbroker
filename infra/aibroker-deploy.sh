#!/bin/bash
# Restricted deploy entrypoint — invoked via authorized_keys command=, so it
# takes no arguments and can do nothing else even if the key leaks. Its only
# input is the commit to deploy (SSH_ORIGINAL_COMMAND), accepted when it is on
# origin/master and does not move the checkout backwards.
#
# Install with: infra/install-deploy.sh (copies this to /usr/local/bin/).
# It lives in the repo, not only on the box, so a change to how production is
# deployed goes through the same review and history as the code it deploys.
#
# 2026-09-02: previously this waited on `aibroker-api` alone and exited 0. That
# made it blind twice over — a sibling service could fail to start, or could
# keep running with a STALE config, and the deploy still reported success. Both
# happened: after a manual `docker run` during a measurement, `compose up -d`
# left a container on its old command while `docker ps` cheerfully reported
# "healthy". Container status
# says nothing about which config a container was started with.
set -euo pipefail

# 2026-10-13: agent-worker / agent-worker-codex sit under `profiles: ["agent"]`, so
# profile-less compose calls never saw them: deploy did not rebuild or recreate
# them and both gates were blind (prod ran PR #56 code at master #62). They are
# handled explicitly below. Keep this list equal to the compose services that
# have `profiles:` (tests/test_deploy_script_profiles.py enforces it). agent-git exists only with
# docker-compose.executor-claude.yml; without it the name matches nothing.
AGENT_SERVICES="agent-worker agent-worker-claude2 agent-worker-codex agent-git"
# The images this script builds. A failed deploy puts the previous ones back under these names.
BUILT_IMAGES="aibroker-api:latest aibroker-agent-worker:latest"

# AIBROKER_DEPLOY_DIR exists only so tests can run this script; the forced-command
# ssh cannot pass env, so prod always uses the default.
REMOTE_DIR="${AIBROKER_DEPLOY_DIR:-/var/www/aibroker}"

# The commit whose gates passed. CI sends it as the ssh command; under command=
# sshd does not run that string, it only hands it over here. Never eval it.
TARGET="${SSH_ORIGINAL_COMMAND:-}"
if [[ ! "$TARGET" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error:: no commit to deploy: expected a full 40-hex commit id"
    exit 2
fi

cd "$REMOTE_DIR"

# One deploy at a time: without the lock two runs could both pass the ancestry
# check below and the older one reset last.
exec 9>.git/aibroker-deploy.lock
flock -w 300 9 || { echo "::error:: another deploy still holds the lock"; exit 15; }

echo "--- git fetch ---"
git fetch --quiet origin master
if ! git merge-base --is-ancestor "$TARGET" origin/master; then
    echo "::error:: $TARGET is not on origin/master"
    exit 13
fi
# Forward only: a late or re-run workflow for an older commit must not roll back.
if ! git merge-base --is-ancestor HEAD "$TARGET"; then
    echo "::error:: refusing to deploy $TARGET: the server is at $(git rev-parse HEAD), which it does not contain"
    exit 14
fi

# ── Schema gate ─────────────────────────────────────────────────────────────
# Code that selects a column the database lacks fails every request that reads the table, and a
# migration is an operator step. So check first, while the checkout and all containers are still the
# old ones, and fail closed when the database cannot answer. This script never applies a migration.
SCHEMA_FILE=infra/sql/required-schema.txt
ask_db() {   # $1 = SQL; sets FOUND. Call it plainly, not in $(...): it ends the deploy.
    FOUND="$(docker exec aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker -d aibroker -Atc "$1" </dev/null)" || {
        echo "::error:: cannot read the database schema; nothing was changed"
        echo "Is aibroker-postgres running? On a new server start it first, then re-run the deploy:"
        echo "  cd $REMOTE_DIR && docker compose up -d --wait postgres"
        exit 16
    }
}
echo "--- schema check ---"
# ls-tree tells "no such file" (empty, status 0) from "git failed": only the first one skips the gate.
SCHEMA_ENTRY="$(git ls-tree --name-only "$TARGET" -- "$SCHEMA_FILE")" || {
    echo "::error:: cannot look up $SCHEMA_FILE in $TARGET; nothing was changed"
    exit 16
}
if [ -n "$SCHEMA_ENTRY" ]; then
    REQUIRED="$(git show "$TARGET:$SCHEMA_FILE")" || {
        echo "::error:: cannot read $SCHEMA_FILE of $TARGET; nothing was changed"
        exit 16
    }
    MISSING=""
    INVALID=""
    NO_TABLE=""
    while read -r kind name migration; do
        case "$kind" in ""|\#*) continue ;; esac
        NAME_RE='^[a-z0-9_]+\.[a-z0-9_]+$'
        if [ "$kind" = function ]; then NAME_RE='^[a-z0-9_]+\.[a-z0-9_]+\([a-z0-9_,]*\)$'; fi
        if [[ ! "$name" =~ $NAME_RE ]]; then kind="unreadable:$kind"; fi
        case "$kind" in
            column)
                SQL="SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = '${name%%.*}' AND column_name = '${name#*.}')" ;;
            index|unique_index)
                SQL="SELECT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid WHERE i.indexrelid = to_regclass('${name#*.}') AND t.relname = '${name%%.*}' AND i.indisvalid"
                if [ "$kind" = unique_index ]; then SQL="$SQL AND i.indisunique"; fi
                SQL="$SQL)" ;;
            function)   # exact signature, SECURITY DEFINER, fixed search_path, closed to PUBLIC, open to the worker role (where it exists)
                SQL="SELECT EXISTS (SELECT 1 FROM pg_proc f WHERE f.oid = to_regprocedure('$name') AND f.prosecdef AND 'search_path=pg_catalog, pg_temp' = ANY (f.proconfig) AND NOT EXISTS (SELECT 1 FROM aclexplode(coalesce(f.proacl, acldefault('f', f.proowner))) a WHERE a.grantee = 0) AND NOT EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname = 'aibroker_agent' AND NOT has_function_privilege(r.oid, f.oid, 'EXECUTE')))" ;;
            *)
                echo "::error:: $SCHEMA_FILE has an unreadable line: $kind $name"
                exit 16 ;;
        esac
        ask_db "$SQL"
        if [ "$FOUND" != "t" ]; then
            echo "::error:: the database has no valid $kind $name (migration $migration)"
            MISSING="$MISSING $migration"
            if [ "$kind" = function ]; then continue; fi
            ask_db "SELECT to_regclass('public.${name%%.*}') IS NOT NULL"
            if [ "$FOUND" != "t" ]; then NO_TABLE="$NO_TABLE ${name%%.*}"; fi
            if [ "$kind" != column ]; then
                # a failed CONCURRENTLY build leaves an index that IF NOT EXISTS in the migration skips
                ask_db "SELECT EXISTS (SELECT 1 FROM pg_index WHERE NOT indisvalid AND indexrelid = to_regclass('${name#*.}'))"
                if [ "$FOUND" = "t" ]; then INVALID="$INVALID ${name#*.}"; fi
            fi
        fi
    done <<< "$REQUIRED"
    if [ -n "$NO_TABLE" ]; then
        echo "Nothing was changed. These tables do not exist at all:$(printf ' %s\n' $NO_TABLE | sort -u | tr -d '\n')"
        echo "Older migrations are missing too, and the ones above fail without them. Apply $REMOTE_DIR/infra/sql/migrations"
        echo "in number order from the first one this database lacks, then re-run the deploy (docs/deploy-ops.md, Schema gate)."
        exit 16
    fi
    if [ -n "$MISSING" ]; then
        echo "Nothing was changed. Read the migration's header, apply it on the server, then re-run the deploy:"
        if [ -n "$INVALID" ]; then
            echo "An index is INVALID and the migration would skip it. If no index build is running, drop it first:"
            for index in $INVALID; do
                echo "  docker exec aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker -c 'DROP INDEX CONCURRENTLY IF EXISTS $index;'"
            done
        fi
        for migration in $(printf '%s\n' $MISSING | sort -u); do
            echo "  git -C $REMOTE_DIR show $TARGET:infra/sql/migrations/$migration | docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker"
        done
        exit 16
    fi
fi

# ── Compose gate ────────────────────────────────────────────────────────────
# A variable the target's compose files require (${X:?}) and the server's .env lacks would stop the first
# `docker compose` call below, after the checkout moved. So let compose read the target's own files with
# this .env first. `config --quiet` starts nothing and prints no values.
in_target() {   # $1 = file at the top of the repository. Call it plainly, not in $(...): a git error ends the deploy.
    local entry
    entry="$(git ls-tree --name-only "$TARGET" -- "$1")" || {
        echo "::error:: cannot look up $1 in $TARGET; nothing was changed"
        exit 17
    }
    [ -n "$entry" ]
}
only_on_server() {   # an untracked file: `git reset --hard` leaves it where it is
    [ -f "$1" ] && ! git ls-files --error-unmatch -- "$1" >/dev/null 2>&1
}
CHECK_DIR=""
PAUSED=""
DEFERRED=""                       # why the workers were not recreated
ACTIVE_AGENT=""
PREVIOUS=""                       # the commit to return to, set once the checkout moves
WORKERS_UP=""                     # set once the workers may run the new image
# Runs on every end of this script. If even this is cut off, the pause expires by itself.
cleanup() {
    local code=$?
    if [ -n "$CHECK_DIR" ]; then rm -rf "$CHECK_DIR"; fi
    # 18 is not a broken release: only the workers wait for a re-run.
    if [ -n "$PREVIOUS" ] && [ "$code" != 0 ] && [ "$code" != 18 ]; then
        DEFERRED=""
        if return_previous; then
            echo "::error::$TARGET was not accepted (exit $code), production is back on $PREVIOUS"
            echo "returned-sha: $PREVIOUS"
        else
            echo "::error::$TARGET was not accepted (exit $code) and the RETURN to $PREVIOUS FAILED: check the server"
        fi
    fi
    if [ -n "$PAUSED" ]; then lift_pause; fi
    if [ -n "$DEFERRED" ]; then
        echo "::error::NOT updated, still on their previous version: $ACTIVE_AGENT. Reason: $DEFERRED"
        echo "The other services are at $TARGET. Re-run this deploy job to finish."
    fi
}
trap cleanup EXIT
echo "--- compose check ---"
if in_target docker-compose.yml; then
    COMPOSE_NAMES=""
    SERVER_FILE=""
    CHECK_ARGS=(--project-directory "$REMOTE_DIR")
    if [ -f .env ]; then
        COMPOSE_NAMES="$(sed -n 's/^COMPOSE_FILE=//p' .env | tail -n 1 | tr -d "\"' \r")"
        CHECK_ARGS+=(--env-file "$REMOTE_DIR/.env")
    fi
    if [ -z "$COMPOSE_NAMES" ]; then
        COMPOSE_NAMES=docker-compose.yml
        # Without COMPOSE_FILE compose also loads an override file: the target's own, or one kept only on the server.
        for name in docker-compose.override.yml docker-compose.override.yaml; do
            if in_target "$name"; then
                COMPOSE_NAMES="$COMPOSE_NAMES:$name"
                break
            elif only_on_server "$name"; then
                SERVER_FILE="$REMOTE_DIR/$name"
                break
            fi
        done
    fi
    CHECK_DIR="$(mktemp -d)"
    for name in $(printf '%s' "$COMPOSE_NAMES" | tr ':' ' '); do
        name="${name#./}"
        PROBLEM=""
        if [[ "$name" == */* ]]; then
            PROBLEM="which is not at the top of the checkout: this check reads compose files only there"
        elif [[ ! "$name" =~ ^docker-compose[a-z0-9.-]*\.ya?ml$ ]]; then
            PROBLEM="but this check reads only files named docker-compose*.yml or docker-compose*.yaml"
        elif ! in_target "$name"; then
            if only_on_server "$name"; then
                PROBLEM="which exists only on this server: commit it, or take it out of COMPOSE_FILE"
            else
                PROBLEM="which $TARGET does not have"
            fi
        elif ! git show "$TARGET:$name" > "$CHECK_DIR/$name"; then
            PROBLEM="which git cannot read from $TARGET"
        fi
        if [ -n "$PROBLEM" ]; then
            echo "::error:: COMPOSE_FILE in .env names $name, $PROBLEM; nothing was changed"
            exit 17
        fi
        CHECK_ARGS+=(-f "$CHECK_DIR/$name")
    done
    if [ -n "$SERVER_FILE" ]; then
        echo "with the server's own $SERVER_FILE"
        CHECK_ARGS+=(-f "$SERVER_FILE")
    fi
    docker compose "${CHECK_ARGS[@]}" --profile agent config --quiet </dev/null || {
        echo "::error:: the compose files of $TARGET do not work with this server's .env; nothing was changed"
        echo "Set the variable named above in $REMOTE_DIR/.env, then re-run the deploy."
        exit 17
    }
fi

# ── Health gate, every service (not just api) ───────────────────────────────
# Services without a healthcheck (the agent workers) report an empty Health; for
# those "running" is all we can assert. `ps -a` so an exited container shows up
# instead of vanishing from the list. Anything still "starting" keeps us waiting;
# "unhealthy" or a non-running state fails the deploy. `ps -a` also lists leftover
# `docker compose run` one-offs (e.g. an exited aibroker-api-run-<hash>); those are
# skipped by name. PS is captured first so a failing `ps` fails the gate instead of looking empty.
services_healthy() {   # sets BAD. Up to 180s
    echo "--- waiting for services (up to 180s) ---"
    local i PS svc health state name
    for i in $(seq 1 60); do
        BAD=""
        PS="$(docker compose --profile agent ps -a --format '{{.Service}}|{{.Health}}|{{.State}}|{{.Name}}')" || return 1
        while IFS='|' read -r svc health state name; do
            [ -z "$svc" ] && continue
            case "$name" in *-run-*) continue ;; esac
            # A stopped, owner-parked worker is not part of this deploy.
            case " $AGENT_SERVICES " in
                *" $svc "*) case " $ACTIVE_AGENT " in *" $svc "*) ;; *) continue ;; esac ;;
            esac
            case "$health" in
                healthy|"") [ "$state" = "running" ] || BAD="$BAD $svc(state=$state)" ;;
                starting)   BAD="$BAD $svc(starting)" ;;
                *)          BAD="$BAD $svc(health=$health)" ;;
            esac
        done <<< "$PS"

        if [ -z "$BAD" ]; then
            echo "all services healthy after $((i * 3))s"
            return 0
        fi
        sleep 3
    done
    return 1
}

# ── Return of the previous version ──────────────────────────────────────────
# Runs from cleanup, where `set -e` is off, so every step says itself what a failure means. The database is
# not touched: migrations only move forward.
return_previous() {
    local image changes
    echo "--- return to $PREVIOUS ---"
    git reset --hard --quiet "$PREVIOUS" || return 1
    for image in $BUILT_IMAGES; do
        docker tag "${image%:*}:previous" "$image" || return 1
    done
    docker compose up -d --remove-orphans || return 1
    if [ -n "$WORKERS_UP" ]; then
        changes="$(planned_changes --profile agent up -d --dry-run --no-deps $ACTIVE_AGENT)" || return 1
        if [ -n "$changes" ]; then
            RUNS_POLLS=20         # 5 minutes: new runs were paused before the workers were replaced
            executor_runs_ended || { DEFERRED=""; return 1; }
            docker compose --profile agent up -d --no-deps $ACTIVE_AGENT || return 1
        fi
    fi
    services_healthy
}

SERVER_HEAD="$(git rev-parse HEAD)"
if [ "$SERVER_HEAD" != "$TARGET" ]; then
    for image in $BUILT_IMAGES; do
        docker tag "$image" "${image%:*}:previous" || { SERVER_HEAD=""; break; }
    done
    PREVIOUS="$SERVER_HEAD"
fi
if [ -z "$PREVIOUS" ]; then echo "no previous version to return to if this deploy fails"; fi

git reset --hard --quiet "$TARGET"
git log --oneline -1

# The build cache is shared by every project of this machine, and Vera's script cleans it when space is short.
# It would take our own deploy lock, which this script already holds, so it gets a path that does not exist.
echo "--- build cache cleanup ---"
BROKER_LOCK=/none/none bash "${SHARED_CLEANUP:-/var/www/vera3/infra/deploy_cleanup.sh}" </dev/null ||
    echo "the build cache was not cleaned"

echo "--- compose build ---"
docker compose build --quiet
# All services of the agent profile share this image. Build it once, after its API
# base, so the image is also ready for workers that are currently stopped.
docker compose --profile agent build --quiet agent-worker

# Stopping a worker is the documented rollback (docs/agent-runs.md): deploy must
# not start a worker the owner stopped, only refresh the ones that are running.
# Capture first: a failing `ps` inside `for ... in $(...)` would not trip `set -e`,
# the script would see "no active workers" and go green (the 2026-10-13 incident again).
find_active_agents() {   # sets ACTIVE_AGENT. Call it plainly, not in $(...)
    local running svc
    running="$(docker compose --profile agent ps --status running --services)"
    ACTIVE_AGENT=""
    for svc in $running; do
        case " $AGENT_SERVICES " in *" $svc "*) ACTIVE_AGENT="$ACTIVE_AGENT $svc" ;; esac
    done
    ACTIVE_AGENT="${ACTIVE_AGENT# }"
    echo "active agent workers: ${ACTIVE_AGENT:-none}"
}
find_active_agents

# What `docker compose <args>` with --dry-run would still change. Fails when compose does not answer with a
# plan: an unreadable plan must not look like "nothing to change".
planned_changes() {
    local plan
    plan="$(docker compose "$@" 2>&1)" && grep -q 'Container ' <<< "$plan" || {
        echo "docker compose gave no plan: $plan"
        return 1
    }
    sed 's/^ *DRY-RUN MODE - *//' <<< "$plan" \
        | grep -vE '(Running|Healthy|Waiting)$' \
        | grep -E '^ *Container ' || true
}

# ── Executor runs finish first ──────────────────────────────────────────────
# Recreating a worker stops the run in it, and an executor run then starts again from zero. So the workers
# take no new executor run (agent/deploy_gate.py reads this lease; chats go on) and the deploy waits for the
# ones that are on. Each poll renews the lease: when a deploy dies, the workers take runs again by themselves.
# Without a confirmed zero the workers are not recreated: the old ones work on and the deploy ends red (exit 18).
# A run whose worker died is ended by the workers' own sweep (fail_stale_agent_runs), which goes on meanwhile.
RUNS_POLL_S=15
RUNS_POLLS=120                # 30 minutes
PAUSE_S=300                   # longer than one `up` of the workers with its stop_grace_period
PAUSE_SQL="INSERT INTO agent_session_leases (account_id, session_id, run_id, lease_until, heartbeat_at, fence) VALUES ('__deploy__', 'executor-runs', 0, (now() AT TIME ZONE 'utc') + interval '$PAUSE_S seconds', now() AT TIME ZONE 'utc', 1) ON CONFLICT (account_id, session_id) DO UPDATE SET lease_until = excluded.lease_until, heartbeat_at = excluded.heartbeat_at"
RUNS_SQL="SELECT count(*) FROM deep_jobs j JOIN agent_runs r ON r.run_id = j.id WHERE j.status = 'running' AND r.executor_project_key IS NOT NULL"
deploy_db() {
    timeout 10 docker exec aibroker-postgres psql -v ON_ERROR_STOP=1 -q -U aibroker -d aibroker -At "$@" </dev/null
}
lift_pause() {
    if [ -z "$PAUSED" ]; then return; fi
    PAUSED=""
    deploy_db -c "DELETE FROM agent_session_leases WHERE account_id = '__deploy__'" >/dev/null 2>&1 || true
}
executor_runs_ended() {   # true only right after the database confirmed both the pause and zero runs
    local poll left=unknown
    PAUSED=1
    for poll in $(seq 0 "$RUNS_POLLS"); do
        if [ "$poll" != 0 ]; then sleep "$RUNS_POLL_S"; fi
        # Two -c = two transactions: the count must see a run claimed just before the pause.
        left="$(deploy_db -c "$PAUSE_SQL" -c "$RUNS_SQL")" || left="unknown"
        if [ "$left" = 0 ]; then return; fi
        if [ $((poll % 4)) = 0 ]; then
            echo "waiting for executor runs: $left on, $((poll * RUNS_POLL_S / 60)) of $((RUNS_POLLS * RUNS_POLL_S / 60)) min"
        fi
    done
    DEFERRED="executor runs still on after $((RUNS_POLLS * RUNS_POLL_S / 60)) min: $left"
    return 1
}

echo "--- compose up ---"
# Without the profile, --remove-orphans leaves profile containers alone (prod:
# the old worker survived every deploy), so a stopped worker stays stopped.
docker compose up -d --remove-orphans
if [ -n "$ACTIVE_AGENT" ]; then
    if ! CHANGES="$(planned_changes --profile agent up -d --dry-run --no-deps $ACTIVE_AGENT)"; then
        DEFERRED="$CHANGES"
    elif [ -n "$CHANGES" ] && executor_runs_ended; then
        find_active_agents        # the owner may have stopped a worker meanwhile
    fi
fi
if [ -z "$DEFERRED" ]; then WORKERS_UP="$ACTIVE_AGENT"; fi
if [ -n "$DEFERRED" ]; then
    lift_pause                    # the old workers go on, with new runs too
elif [ -n "$ACTIVE_AGENT" ]; then
    docker compose --profile agent up -d --no-deps $ACTIVE_AGENT
fi

# ── Drift gate ──────────────────────────────────────────────────────────────
# `up -d --dry-run` reports what a SECOND `up` would still have to do. On a
# fully-applied deploy that is nothing: every line ends in Running / Healthy /
# Waiting. Any other verb (Recreate, Create, Start, Restart) means a container
# is NOT running the config we just deployed — which is exactly the failure the
# old health-only check could not see.
echo "--- drift check ---"
DRIFT="$(planned_changes up -d --dry-run)" || true      # no plan: its message is the drift
if [ -n "$DRIFT" ]; then
    echo "::error:: containers are NOT running the deployed config:"
    echo "$DRIFT"
    echo "Re-run 'docker compose up -d' and investigate — a manual 'docker run'"
    echo "or 'docker restart' on a compose-managed container is the usual cause."
    exit 12
fi
if [ -n "$ACTIVE_AGENT" ] && [ -z "$DEFERRED" ]; then
    DRIFT="$(planned_changes --profile agent up -d --dry-run --no-deps $ACTIVE_AGENT)" || true
    if [ -n "$DRIFT" ]; then
        echo "::error:: agent workers are NOT running the deployed config:"
        echo "$DRIFT"
        exit 12
    fi
fi
if [ -z "$DEFERRED" ]; then echo "all services match the compose file"; fi

if services_healthy; then
    if [ -n "$DEFERRED" ]; then exit 18; fi      # cleanup says what is not updated
    for image in $BUILT_IMAGES; do
        docker image rm "${image%:*}:previous" >/dev/null 2>&1 || true
    done
    # CI fails the deploy unless this line names the commit it sent.
    echo "deployed-sha: $(git rev-parse HEAD)"
    exit 0
fi

echo "::error:: services not ready:${BAD:- docker compose gave no list}"
docker compose --profile agent ps -a
for svc in $BAD; do
    name="${svc%%(*}"
    echo "--- logs: $name ---"
    docker compose --profile agent logs --tail 30 "$name" || true
done
exit 11
