#!/bin/sh
#
# Generate Nginx Configs from Registry (Unified Format)
# Reads registry.json and generates nginx upstream/server configs
#
# Registry format (unified apps format):
# {
#   "apps": {
#     "myapp": {
#       "domain": "myapp.local",
#       "services": [
#         { "name": "api", "subdomain": "api", "container": "myapp-api-1", "port": 3000, "protocol": "http" }
#         (optional "maxBody": "0" | "<n>[kmg]" - the largest request body the service takes; none = nginx's 1 MiB)
#       ],
#       "modes": ["local"],
#       "updated_at": "..."
#     }
#   }
# }
#
# Usage: generate-nginx-configs.sh <registry-file> <output-dir>

set -e

REGISTRY_FILE="$1"
OUTPUT_DIR="$2"

if [ -z "$REGISTRY_FILE" ] || [ -z "$OUTPUT_DIR" ]; then
    echo "Usage: $0 <registry-file> <output-dir>"
    exit 1
fi

if [ ! -f "$REGISTRY_FILE" ]; then
    echo "ERROR: Registry file not found: $REGISTRY_FILE"
    exit 1
fi

# Create output directory if it doesn't exist
mkdir -p "$OUTPUT_DIR"

# Serialize generators. Never expose an empty/partial fragment set to reloads.
exec 9>"$OUTPUT_DIR/.generation.lock"
flock -x 9
TEMP_DIR=$(mktemp -d "$OUTPUT_DIR/.generation.XXXXXX")
trap 'rm -rf "$TEMP_DIR"' EXIT
cp "$REGISTRY_FILE" "$TEMP_DIR/registry.json"
REGISTRY_FILE="$TEMP_DIR/registry.json"
jq -e 'type == "object" and (.apps | type == "object")' "$REGISTRY_FILE" >/dev/null
APPS=$(jq -r '.apps | to_entries[] | select(.value.services | type == "array" and length > 0) | .key' "$REGISTRY_FILE")

# Container names are resolved while nginx runs, never only when it loads: an app whose container is missing (not yet
# started, stopped, being moved) answers 502 alone, and every other name keeps working. With names resolved at load,
# one missing container made the whole configuration invalid and took every name of this device down. The resolver
# is the one this container already uses (Docker's own on a Docker network); without one, the load-time form is kept.
RESOLVER_FILE="${RESOLV_CONF:-/etc/resolv.conf}"
RESOLVER=$(awk '$1 == "nameserver" && $2 != "" { print $2; exit }' "$RESOLVER_FILE" 2>/dev/null || true)
case "$RESOLVER" in
    *:*) RESOLVER="[$RESOLVER]" ;;
esac
if [ -n "$RESOLVER" ]; then
    cat > "$TEMP_DIR/00-isle-resolver.conf" <<EOF
# Containers are looked up while running (resolve), so one missing container affects only its own name
resolver $RESOLVER valid=10s ipv6=off;
EOF
else
    echo "Warning: no nameserver in $RESOLVER_FILE; container names are resolved at load, so one missing container stops the proxy"
fi

APP_COUNT=$(echo "$APPS" | wc -l)
echo "Generating configs for $APP_COUNT app(s)..."

# Generate a config for each app
echo "$APPS" | while IFS= read -r APP_NAME; do
    if [ -z "$APP_NAME" ]; then
        continue
    fi

    # Extract app details
    APP_DOMAIN=$(jq -r ".apps.\"$APP_NAME\".domain // \"\"" "$REGISTRY_FILE" 2>/dev/null)

    if [ -z "$APP_DOMAIN" ] || [ "$APP_DOMAIN" = "null" ]; then
        echo "  Warning: No domain for app: $APP_NAME, skipping"
        continue
    fi

    # Sanitize app name for file name
    SAFE_APP_NAME=$(echo "$APP_NAME" | sed 's/[^a-zA-Z0-9._-]/_/g')
    CONFIG_FILE="$TEMP_DIR/${SAFE_APP_NAME}.conf"

    echo "  Generating config for app: $APP_NAME ($APP_DOMAIN)"

    # Start config file
    cat > "$CONFIG_FILE" <<EOF
# Auto-generated config for app: $APP_NAME
# Domain: $APP_DOMAIN
# Managed by the shared Isle registry generator
EOF

    # Iterate over each service in the app
    SERVICE_COUNT=$(jq -r ".apps.\"$APP_NAME\".services | length" "$REGISTRY_FILE" 2>/dev/null || echo "0")

    SERVICE_INDEX=0
    while [ "$SERVICE_INDEX" -lt "$SERVICE_COUNT" ]; do
        SVC_NAME=$(jq -r ".apps.\"$APP_NAME\".services[$SERVICE_INDEX].name // \"\"" "$REGISTRY_FILE")
        SVC_SUBDOMAIN=$(jq -r ".apps.\"$APP_NAME\".services[$SERVICE_INDEX].subdomain // \"\"" "$REGISTRY_FILE")
        SVC_CONTAINER=$(jq -r ".apps.\"$APP_NAME\".services[$SERVICE_INDEX].container // \"\"" "$REGISTRY_FILE")
        SVC_PORT=$(jq -r ".apps.\"$APP_NAME\".services[$SERVICE_INDEX].port // 80" "$REGISTRY_FILE")
        SVC_PROTOCOL=$(jq -r ".apps.\"$APP_NAME\".services[$SERVICE_INDEX].protocol // \"http\"" "$REGISTRY_FILE")
        SVC_MAX_BODY=$(jq -r ".apps.\"$APP_NAME\".services[$SERVICE_INDEX].maxBody // \"\" | tostring" "$REGISTRY_FILE")

        if [ -z "$SVC_CONTAINER" ] || [ "$SVC_CONTAINER" = "null" ]; then
            echo "    Warning: No container for service $SVC_NAME, skipping"
            SERVICE_INDEX=$((SERVICE_INDEX + 1))
            continue
        fi

        # Build the server_name from subdomain + domain
        if [ -n "$SVC_SUBDOMAIN" ] && [ "$SVC_SUBDOMAIN" != "null" ]; then
            SERVER_NAME="${SVC_SUBDOMAIN}.${APP_DOMAIN}"
        else
            SERVER_NAME="${APP_DOMAIN}"
        fi

        # If domain ends in .local, also add .isle variant for dual-domain support
        ISLE_DOMAIN=$(echo "$SERVER_NAME" | sed 's/\.local$/.isle/')
        if [ "$ISLE_DOMAIN" != "$SERVER_NAME" ]; then
            SERVER_NAME_DIRECTIVE="${SERVER_NAME} ${ISLE_DOMAIN}"
        else
            SERVER_NAME_DIRECTIVE="${SERVER_NAME}"
        fi

        # A declared request-body size: written only when it reads as one. Anything else keeps the default (1 MiB).
        BODY_SERVER=""
        BODY_LOCATION=""
        if [ -n "$SVC_MAX_BODY" ]; then
            BODY_OK=0
            case "$SVC_MAX_BODY" in
                *[!0-9kmg]*) ;;   # any other character, a line break among them: grep reads line by line
                *) ! printf '%s\n' "$SVC_MAX_BODY" | grep -Eqx '0|[1-9][0-9]{0,5}[kmg]?' || BODY_OK=1 ;;
            esac
            if [ "$BODY_OK" = 1 ]; then
                BODY_SERVER="
    # The largest request body this service declared (isle app deploy --max-upload)
    client_max_body_size ${SVC_MAX_BODY};"
                BODY_LOCATION="

        # A declared upload is passed on as it arrives, never first kept whole by the agent
        proxy_request_buffering off;"
            else
                echo "    Warning: service $SVC_NAME has an unreadable maxBody; the default (1 MiB) is kept"
            fi
        fi

        # Sanitize upstream name
        SAFE_UPSTREAM=$(echo "${SAFE_APP_NAME}_${SVC_NAME}" | sed 's/[^a-zA-Z0-9_]/_/g')

        echo "    Service: $SVC_NAME -> ${SVC_CONTAINER}:${SVC_PORT} (${SERVER_NAME_DIRECTIVE})"

        cat >> "$CONFIG_FILE" <<EOF

# Service: $SVC_NAME
upstream ${SAFE_UPSTREAM}_backend {${RESOLVER:+
    zone ${SAFE_UPSTREAM}_backend 64k;}
    server ${SVC_CONTAINER}:${SVC_PORT}${RESOLVER:+ resolve};
    keepalive 32;
}

server {
    listen 80;
    listen [::]:80;
    server_name ${SERVER_NAME_DIRECTIVE};

    # Redirect HTTP to HTTPS
    location / {
        return 301 https://\$host\$request_uri;
    }
}

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name ${SERVER_NAME_DIRECTIVE};

    # SSL certificates
    ssl_certificate /etc/nginx/ssl/certs/${APP_DOMAIN}.crt;
    ssl_certificate_key /etc/nginx/ssl/keys/${APP_DOMAIN}.key;${BODY_SERVER}

    # Proxy to backend
    location / {
        proxy_pass ${SVC_PROTOCOL}://${SAFE_UPSTREAM}_backend;
        proxy_http_version 1.1;

        # Standard proxy headers
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header X-Forwarded-Host \$host;
        proxy_set_header X-Forwarded-Port \$server_port;

        # WebSocket support
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";

        # Timeouts
        proxy_connect_timeout 60s;
        proxy_send_timeout 60s;
        proxy_read_timeout 60s;

        # Buffering
        proxy_buffering on;
        proxy_buffer_size 4k;
        proxy_buffers 8 4k;
        proxy_busy_buffers_size 8k;${BODY_LOCATION}
    }
}
EOF

        SERVICE_INDEX=$((SERVICE_INDEX + 1))
    done

done

# Validate the complete candidate using nginx itself before publication.
MAIN_CONFIG="${NGINX_MAIN_CONFIG:-/etc/nginx/nginx.conf}"
[ -f "$MAIN_CONFIG" ] || { echo "Missing nginx main configuration" >&2; exit 1; }
[ -n "$APPS" ] || : > "$TEMP_DIR/empty.conf"
sed "s|include /etc/nginx/configs/\*.conf;|include $TEMP_DIR/*.conf;|" "$MAIN_CONFIG" > "$TEMP_DIR/main.candidate"
grep -F "include $TEMP_DIR/*.conf;" "$TEMP_DIR/main.candidate" >/dev/null || { echo 'Main nginx config lacks the managed include' >&2; exit 1; }
nginx -t -c "$TEMP_DIR/main.candidate" || exit 1
cat "$TEMP_DIR"/*.conf > "$TEMP_DIR/complete.candidate"
if ! cmp -s "$TEMP_DIR/complete.candidate" "$OUTPUT_DIR/isle-generated.conf"; then
    chmod 644 "$TEMP_DIR/complete.candidate"
    mv -f "$TEMP_DIR/complete.candidate" "$OUTPUT_DIR/isle-generated.conf"
fi
# Migration: remove legacy per-app files only AFTER the complete replacement exists.
# Any concurrent reload during this one-time overlap either sees the old valid set
# or rejects duplicate upstreams and keeps its previous running configuration.
for fragment in "$OUTPUT_DIR"/*.conf; do
    [ "$fragment" = "$OUTPUT_DIR/isle-generated.conf" ] || rm -f "$fragment"
done
echo 'Published complete validated proxy configuration'
