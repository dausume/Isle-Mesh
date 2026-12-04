#!/bin/bash
# Run proxy-transaction.sh in the agent's own image (its nginx, jq, curl, flock), disposable, --network none.
# The image has no openssl, so the certificates are made here with this machine's openssl, and a stand-in `openssl`
# inside the container hands them out by name (req, x509) and does the TLS handshake checks with curl (s_client).
#
#   isle-agent/tests/run-proxy-transaction.sh [image]     default: the image of the running isle-remote-agent
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${1:-$(docker inspect isle-remote-agent --format '{{.Config.Image}}')}"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/certs" "$WORK/bin"
C="$WORK/certs"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -keyout "$C/ca.key" -out "$C/ca.crt" -subj /CN=IsolatedTestCA >/dev/null 2>&1
for domain in api.polari.isle unrelated.isle missing.isle; do
    openssl req -new -newkey rsa:2048 -nodes -keyout "$C/$domain.key" -out "$WORK/server.csr" -subj "/CN=$domain" >/dev/null 2>&1
    printf 'subjectAltName=DNS:%s\n' "$domain" > "$WORK/extensions"
    openssl x509 -req -in "$WORK/server.csr" -CA "$C/ca.crt" -CAkey "$C/ca.key" -CAcreateserial -days 1 \
        -extfile "$WORK/extensions" -out "$C/$domain.crt" >/dev/null 2>&1
done
chmod -R a+rX "$WORK"
cat > "$WORK/bin/openssl" <<'SHIM'
#!/bin/sh
# Stand-in openssl: req/x509 copy the certificate or key made outside by its file name; s_client is a curl handshake.
if [ "$1" = s_client ]; then
    target=127.0.0.1:443; name=
    while [ $# -gt 0 ]; do
        case "$1" in -connect) target=$2; shift ;; -servername) name=$2; shift ;; esac; shift
    done
    if [ -n "$name" ]; then
        exec curl --silent --insecure --max-time 3 --output /dev/null --resolve "$name:${target##*:}:${target%%:*}" "https://$name:${target##*:}/"
    fi
    exec curl --silent --insecure --max-time 3 --output /dev/null "https://$target/"
fi
while [ $# -gt 0 ]; do
    case "$1" in
        -keyout|-out)
            base=$(basename "$2")
            if [ -f "/pregen/$base" ]; then cp "/pregen/$base" "$2"; else : > "$2"; fi
            shift ;;
    esac
    shift
done
SHIM
chmod 755 "$WORK/bin/openssl"
docker run --rm --network none -e PATH="/shim:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    -v "$HERE/..:/source:ro" -v "$C:/pregen:ro" -v "$WORK/bin:/shim:ro" \
    --entrypoint sh "$IMAGE" /source/tests/proxy-transaction.sh
