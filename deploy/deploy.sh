#!/usr/bin/env sh
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

set -eu

CDPATH=
export CDPATH
SCRIPT_DIR=$(dirname "$0")
SCRIPT_DIR=$(cd "$SCRIPT_DIR" && pwd)
PROJECT_DIR=$(cd "$SCRIPT_DIR/.." && pwd)
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE="$PROJECT_DIR/compose.yaml"
CERT_DIR="$PROJECT_DIR/deploy/certs"
CONTAINER_CERT_DIR=/etc/codecoverage-agent/certs

fail() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

info() {
    printf '%s\n' "$*"
}

require_command() {
    command -v "$1" >/dev/null 2>&1 || fail "required command not found: $1"
}

initialize_config() {
    if [ -e "$ENV_FILE" ]; then
        fail "$ENV_FILE already exists"
    fi
    cp "$PROJECT_DIR/.env.example" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    current_uid=$(id -u)
    current_gid=$(id -g)
    sed -i "s/^APP_UID=.*/APP_UID=$current_uid/" "$ENV_FILE"
    sed -i "s/^APP_GID=.*/APP_GID=$current_gid/" "$ENV_FILE"
    info "Created $ENV_FILE with APP_UID=$current_uid and APP_GID=$current_gid."
    info "Set WORKSPACE_ROOT, CODEGRAPH_HOME and MODEL_SERVICE_URL, then run: ./deploy/deploy.sh up"
    info "If the model service uses a private CA, set QGENIE_CA_SHA256 and run ./deploy/deploy.sh install-ca first."
}

set_env_value() {
    if grep -q "^$1=" "$ENV_FILE"; then
        sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"
    else
        printf '%s=%s
' "$1" "$2" >>"$ENV_FILE"
    fi
}

normalize_fingerprint() {
    printf '%s' "$1" | tr -d ': ' | tr 'a-f' 'A-F'
}

# The TLS endpoint of MODEL_SERVICE_URL in .env, as MODEL_SERVICE_HOST and
# MODEL_SERVICE_PORT. There is no default model service.
read_model_service() {
    MODEL_SERVICE_URL=${MODEL_SERVICE_URL:-$(read_env MODEL_SERVICE_URL)}
    [ -n "$MODEL_SERVICE_URL" ] ||
        fail "MODEL_SERVICE_URL is not set in $ENV_FILE; set it to the model service base URL"
    case "$MODEL_SERVICE_URL" in
        https://*) ;;
        *) fail "MODEL_SERVICE_URL must be an https:// URL: $MODEL_SERVICE_URL" ;;
    esac
    authority=${MODEL_SERVICE_URL#https://}
    authority=${authority%%/*}
    authority=${authority##*@}
    MODEL_SERVICE_HOST=${authority%%:*}
    MODEL_SERVICE_PORT=443
    case "$authority" in
        *:*) MODEL_SERVICE_PORT=${authority#*:} ;;
    esac
    [ -n "$MODEL_SERVICE_HOST" ] || fail "MODEL_SERVICE_URL has no host: $MODEL_SERVICE_URL"
}

# Fetch the chain the model service presents, keep only the root whose fingerprint
# matches QGENIE_CA_SHA256, and confirm that root validates the live chain. A
# different root is never trusted.
install_ca() {
    [ -f "$ENV_FILE" ] || fail "missing $ENV_FILE; run ./deploy/deploy.sh init first"
    require_command openssl
    read_model_service
    endpoint="$MODEL_SERVICE_HOST:$MODEL_SERVICE_PORT"
    expected=${QGENIE_CA_SHA256:-$(read_env QGENIE_CA_SHA256)}
    [ -n "$expected" ] ||
        fail "QGENIE_CA_SHA256 is not set in $ENV_FILE; set it to the SHA-256 fingerprint of the model service root CA, verified with the service operator"
    expected=$(normalize_fingerprint "$expected")
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    info "Fetching the certificate chain presented by $endpoint..."
    openssl s_client -connect "$endpoint" -servername "$MODEL_SERVICE_HOST" -showcerts         </dev/null >"$work/chain.txt" 2>/dev/null || true
    awk -v dir="$work" '
        /-----BEGIN CERTIFICATE-----/ { count++; file = dir "/cert-" count ".pem" }
        file != "" { print > file }
        /-----END CERTIFICATE-----/ { close(file); file = "" }
    ' "$work/chain.txt"
    found=
    for certificate in "$work"/cert-*.pem; do
        [ -f "$certificate" ] || continue
        fingerprint=$(openssl x509 -noout -fingerprint -sha256 -in "$certificate" | cut -d= -f2)
        if [ "$(normalize_fingerprint "$fingerprint")" = "$expected" ]; then
            found=$certificate
        fi
    done
    if [ -z "$found" ]; then
        if [ ! -f "$work/cert-1.pem" ]; then
            fail "cannot reach $endpoint from this host; check DNS, proxy, and firewall"
        fi
        fail "$MODEL_SERVICE_HOST did not present the expected root CA (SHA-256 $expected); copy the service's root CA PEM to deploy/certs/ manually, or check QGENIE_CA_SHA256"
    fi
    openssl s_client -connect "$endpoint" -servername "$MODEL_SERVICE_HOST"         -CAfile "$found" -verify_return_error </dev/null >/dev/null 2>&1 ||
        fail "the root CA matching QGENIE_CA_SHA256 does not validate the $MODEL_SERVICE_HOST certificate chain"
    mkdir -p "$CERT_DIR"
    cp "$found" "$CERT_DIR/qgenie-ca-bundle.pem"
    chmod 644 "$CERT_DIR/qgenie-ca-bundle.pem"
    set_env_value QGENIE_CA_BUNDLE "$CONTAINER_CERT_DIR/qgenie-ca-bundle.pem"
    info "Installed the $MODEL_SERVICE_HOST root CA at deploy/certs/qgenie-ca-bundle.pem and set QGENIE_CA_BUNDLE."
}

# Probe the model service from inside the running container without an API key.
# The Web service stays up on failure, but the deployment is reported as incomplete.
verify_qgenie() {
    read_model_service
    info "Checking $MODEL_SERVICE_HOST TLS trust and reachability from the container..."
    if result=$(compose exec -T app codecoverage-agent check-qgenie 2>&1); then
        info "$MODEL_SERVICE_HOST is reachable and its certificate is trusted."
        return 0
    fi
    printf '%s
' "$result" >&2
    fail "the Web application is running, but Load models will fail until $MODEL_SERVICE_HOST is reachable; see docs/deployment.md#troubleshooting"
}

load_config() {
    [ -f "$ENV_FILE" ] || fail "missing $ENV_FILE; run ./deploy/deploy.sh init first"
    WORKSPACE_ROOT=${WORKSPACE_ROOT:-$(read_env WORKSPACE_ROOT)}
    CODEGRAPH_HOME=${CODEGRAPH_HOME:-$(read_env CODEGRAPH_HOME)}
    CODEGRAPH_EXECUTABLE=${CODEGRAPH_EXECUTABLE:-$(read_env CODEGRAPH_EXECUTABLE)}
    APP_UID=${APP_UID:-$(read_env APP_UID)}
    APP_GID=${APP_GID:-$(read_env APP_GID)}
    APP_BIND_ADDRESS=${APP_BIND_ADDRESS:-$(read_env APP_BIND_ADDRESS)}
    APP_PORT=${APP_PORT:-$(read_env APP_PORT)}
    DATA_DIR=${DATA_DIR:-$(read_env DATA_DIR)}
    QGENIE_CA_BUNDLE=${QGENIE_CA_BUNDLE:-$(read_env QGENIE_CA_BUNDLE)}
    MODEL_SERVICE_URL=${MODEL_SERVICE_URL:-$(read_env MODEL_SERVICE_URL)}
}

read_env() {
    awk -v key="$1" '
        index($0, key "=") == 1 {
            value = substr($0, length(key) + 2)
            sub(/\r$/, "", value)
            print value
        }
    ' "$ENV_FILE" | tail -n 1
}

absolute_from_project() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s/%s\n' "$PROJECT_DIR" "$1" ;;
    esac
}

compose() {
    docker compose --project-directory "$PROJECT_DIR" --env-file "$ENV_FILE" \
        -f "$COMPOSE_FILE" "$@"
}

doctor() {
    load_config
    require_command docker
    docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 is required"
    docker info >/dev/null 2>&1 || fail "cannot connect to the Docker daemon"

    : "${WORKSPACE_ROOT:?Set WORKSPACE_ROOT in .env}"
    : "${CODEGRAPH_HOME:?Set CODEGRAPH_HOME in .env}"
    : "${CODEGRAPH_EXECUTABLE:=/opt/codegraph/codegraph}"
    : "${APP_UID:?Set APP_UID in .env}"
    : "${APP_GID:?Set APP_GID in .env}"
    : "${DATA_DIR:=./agent-data}"
    : "${MODEL_SERVICE_URL:?Set MODEL_SERVICE_URL in .env to the model service base URL}"

    case "$APP_UID:$APP_GID" in
        *[!0-9:]*|:*|*:) fail "APP_UID and APP_GID must be numeric" ;;
    esac
    [ -d "$WORKSPACE_ROOT" ] || fail "WORKSPACE_ROOT is not a directory: $WORKSPACE_ROOT"
    [ -r "$WORKSPACE_ROOT" ] || fail "WORKSPACE_ROOT is not readable: $WORKSPACE_ROOT"
    [ -w "$WORKSPACE_ROOT" ] || fail "WORKSPACE_ROOT must be writable: $WORKSPACE_ROOT"
    [ -d "$CODEGRAPH_HOME" ] || fail "CODEGRAPH_HOME is not a directory: $CODEGRAPH_HOME"

    if [ -n "$QGENIE_CA_BUNDLE" ]; then
        case "$QGENIE_CA_BUNDLE" in
            /etc/codecoverage-agent/certs/*)
                qgenie_ca_file=${QGENIE_CA_BUNDLE#/etc/codecoverage-agent/certs/}
                ;;
            *)
                fail "QGENIE_CA_BUNDLE must be below /etc/codecoverage-agent/certs"
                ;;
        esac
        case "$qgenie_ca_file" in
            ""|*/*|*..*) fail "QGENIE_CA_BUNDLE must name one file in deploy/certs" ;;
        esac
        host_qgenie_ca="$CERT_DIR/$qgenie_ca_file"
        [ -f "$host_qgenie_ca" ] || fail "QGENIE CA bundle not found: $host_qgenie_ca; run ./deploy/deploy.sh install-ca"
        [ -r "$host_qgenie_ca" ] || fail "QGENIE CA bundle is not readable: $host_qgenie_ca"
        grep -q -- "-----BEGIN CERTIFICATE-----" "$host_qgenie_ca" ||
            fail "QGENIE CA bundle is not a PEM certificate file: $host_qgenie_ca"
    else
        info "warning: QGENIE_CA_BUNDLE is empty; if the model service uses a private CA, run ./deploy/deploy.sh install-ca" >&2
    fi

    case "$CODEGRAPH_EXECUTABLE" in
        /opt/codegraph/*) codegraph_relative=${CODEGRAPH_EXECUTABLE#/opt/codegraph/} ;;
        *) fail "CODEGRAPH_EXECUTABLE must be below /opt/codegraph inside the container" ;;
    esac
    host_codegraph="$CODEGRAPH_HOME/$codegraph_relative"
    [ -f "$host_codegraph" ] || fail "CodeGraph executable not found: $host_codegraph"
    [ -x "$host_codegraph" ] || fail "CodeGraph is not executable: $host_codegraph"

    data_path=$(absolute_from_project "$DATA_DIR")
    mkdir -p "$data_path/home" "$data_path/backups" "$PROJECT_DIR/backups"
    [ -w "$data_path" ] || fail "DATA_DIR is not writable: $data_path"

    compose config >/dev/null
    info "Deployment checks passed."
}

# The host to put in the printed URL: 0.0.0.0 listens everywhere but is not an
# address to open, so name this machine instead.
public_host() {
    case "${APP_BIND_ADDRESS:-0.0.0.0}" in
        0.0.0.0 | "::") hostname -f 2>/dev/null || hostname ;;
        *) printf '%s
' "$APP_BIND_ADDRESS" ;;
    esac
}

wait_until_healthy() {
    container_id=$(compose ps -q app)
    [ -n "$container_id" ] || fail "application container was not created"
    attempts=0
    while [ "$attempts" -lt 45 ]; do
        status=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id")
        case "$status" in
            healthy)
                info "CodeCoverageAgent is healthy at http://$(public_host):${APP_PORT:-8080}"
                return 0
                ;;
            unhealthy)
                compose logs --tail 100 app >&2
                fail "application container is unhealthy"
                ;;
        esac
        attempts=$((attempts + 1))
        sleep 2
    done
    compose logs --tail 100 app >&2
    fail "application did not become healthy within 90 seconds"
}

verify_codegraph_runtime() {
    info "Verifying that the pinned CodeGraph version runs inside the Linux container..."
    if ! result=$(compose run --rm --no-deps app check-codegraph 2>&1); then
        printf '%s\n' "$result" >&2
        fail "CodeGraph cannot run in the container or is not the version this release requires"
    fi
}

backup() {
    load_config
    require_command docker
    : "${DATA_DIR:=./agent-data}"
    timestamp=$(date -u +%Y%m%dT%H%M%SZ)
    database_backup="/data/backups/agent-$timestamp.db"
    compose exec -T app codecoverage-agent --data-dir /data operator backup \
        --output "$database_backup" >/dev/null
    data_path=$(absolute_from_project "$DATA_DIR")
    archive="$PROJECT_DIR/backups/codecoverage-agent-$timestamp.tar.gz"
    tar -czf "$archive" -C "$data_path" .
    info "Backup written to $archive"
}

usage() {
    cat <<'EOF'
Usage: ./deploy/deploy.sh COMMAND

Deploys the CodeCoverageAgent Web application with Docker Compose.

Commands:
  init         Create .env with the current user's UID and GID
  install-ca   Install the MODEL_SERVICE_URL root CA matching QGENIE_CA_SHA256 into deploy/certs/
  doctor       Validate Docker, mounts, permissions, and Compose configuration
  up           Build, start, wait for health, and check model service reachability
  check-qgenie Check model service TLS trust and reachability from the running container
  down         Stop and remove the application container
  restart      Restart the application and wait for health
  logs         Follow application logs
  status       Show container status
  backup       Create a consistent database backup and archive all durable state
EOF
}

command_name=${1:-}
case "$command_name" in
    init)
        initialize_config
        ;;
    install-ca)
        install_ca
        ;;
    doctor)
        doctor
        ;;
    up)
        doctor
        compose build
        verify_codegraph_runtime
        compose up --detach --no-build --remove-orphans
        wait_until_healthy
        verify_qgenie
        ;;
    check-qgenie)
        load_config
        verify_qgenie
        ;;
    down)
        load_config
        compose down
        ;;
    restart)
        doctor
        compose restart app
        wait_until_healthy
        verify_qgenie
        ;;
    logs)
        load_config
        compose logs --follow --tail 200 app
        ;;
    status)
        load_config
        compose ps
        ;;
    backup)
        backup
        ;;
    *)
        usage
        [ -n "$command_name" ] && exit 1
        ;;
esac
