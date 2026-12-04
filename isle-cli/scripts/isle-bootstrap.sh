#!/bin/bash
# isle-bootstrap.sh — the REMOTE INSTALLER (handoff ISLE_ONBOARDING
# §5b — Dustin's §33 goal): ONE flow on a fresh device → a mesh
# member with the Isle App Store, from which the user installs
# whatever else the device needs.
#
# STANDALONE — runs before the isle CLI exists here. Served at
# https://apt.isle/isle-bootstrap.sh; `isle core-install` prints its
# SHA-256 so a remote can verify what it fetched.
#
#   sudo bash isle-bootstrap.sh --fingerprint <CA sha256>
#        [--core <ip>] [--host]
#
# Flow:
#   1. fetch the isle root CA and VERIFY THE FINGERPRINT (the trust
#      decision — abort on mismatch); trust it system-wide
#   2. enable apt-on-mesh (archive key over the now-CA-authenticated
#      channel, the apt pin, signed-by source)
#   3. apt install isle-mesh-cli + isle-app-store (pulls the
#      polari-shell-core runtime via Depends)
#   4. isle onboard [--host]  (trust/reach/register/stage tiers)
set -u
G="\033[0;32m"; Y="\033[1;33m"; R="\033[0;31m"; N="\033[0m"
ok(){ echo -e "${G}[ OK ]${N} $*"; }
warn(){ echo -e "${Y}[WARN]${N} $*"; }
die(){ echo -e "${R}[FAIL]${N} $*"; exit 1; }

UPDATE_ONLY=0; RELEASE=""
FP=""; CORE=""; WANT_HOST=0; INSTALL_MODE=$(cat /etc/polari/install-mode 2>/dev/null || echo online)
while [ $# -gt 0 ]; do case "$1" in
    --update) UPDATE_ONLY=1; shift ;;
    --release) RELEASE="$2"; shift 2 ;;
    --fingerprint) FP="$2"; shift 2 ;;
    --core) CORE="$2"; shift 2 ;;
    --host) WANT_HOST=1; shift ;;
    --offline) INSTALL_MODE="offline"; shift ;;
    --online) INSTALL_MODE="online"; shift ;;
    *) die "unknown bootstrap option: $1" ;;
esac; done
[ -n "$FP" ] || [ "$UPDATE_ONLY" = 1 ] || die "usage: sudo bash isle-bootstrap.sh --fingerprint <CA sha256> [--core <ip>] [--host]
(the fingerprint comes from the core's 'isle core-install' output — verify it out-of-band)"
[ "$(id -u)" = 0 ] || die "run with sudo (installs packages + trust)"
command -v openssl >/dev/null || die "openssl required"
command -v curl >/dev/null || command -v wget >/dev/null \
    || die "curl or wget required"

if [ "$UPDATE_ONLY" = 1 ]; then
    [ -f /etc/isle-mesh/agent/agent.mode ] || die "--update requires existing membership"
    [[ "$RELEASE" =~ ^[a-f0-9]{64}$ ]] || die "--update requires --release <reviewed immutable release-id>"
fi

norm(){ echo "$1" | tr -d ': ' | tr '[:lower:]' '[:upper:]'; }

# first-trust: fetch INSECURELY (pre-trust — the CA we fetch is what gets
# fingerprint-verified); curl preferred, wget on fresh boxes
fetch_k(){ # $1 url, $2 out
    if command -v curl >/dev/null; then
        curl --http1.1 --fail -sk --max-time 8 -o "$2" "$1"
    else
        wget -q --timeout=8 --no-check-certificate -O "$2" "$1"
    fi
}
# fetch AUTHENTICATED by the isle root CA
fetch_ca(){ # $1 url, $2 out
    if command -v curl >/dev/null; then
        curl --http1.1 -sf --max-time 8 --cacert /etc/isle-mesh/ca/isle-root.crt --capath /nonexistent -o "$2" "$1"
    else
        # wget also trusts the system's certificates beside the named file, and has no option against that; the two
        # settings make the isle's root the only thing trusted (measured, wget 1.21 built with OpenSSL)
        SSL_CERT_DIR=/nonexistent SSL_CERT_FILE=/etc/isle-mesh/ca/isle-root.crt \
            wget -q --timeout=8 --ca-certificate=/etc/isle-mesh/ca/isle-root.crt -O "$2" "$1"
    fi
}

echo "Isle bootstrap — making $(hostname) a mesh member (one flow)"

# no .isle DNS yet (not attached to the isle's network path)? pin
# the service names to --core so every later step (incl. apt, which
# cannot --resolve) works; isle DNS supersedes this once joined
for d in trust.isle apt.isle; do
    if ! getent hosts "$d" >/dev/null 2>&1; then
        [ -n "$CORE" ] || die ".isle DNS does not resolve here and no --core given"
        grep -q " $d\$" /etc/hosts || echo "$CORE $d" >> /etc/hosts
        warn ".isle DNS absent — pinned $d → $CORE in /etc/hosts"
    fi
done

# Existing members can retain authenticated trust; no reset or onboard.

# ---- 1. the isle root CA, fingerprint-verified ----
echo
echo "==> 1/4 isle CA (fingerprint-verified)"
TMP=$(mktemp)
if [ -z "$FP" ] && [ "$UPDATE_ONLY" = 1 ]; then
    fetch_ca https://apt.isle/isle-root.crt "$TMP" || die "Existing trust cannot authenticate core; use independently verified --fingerprint, never auto-trust a reset root"
    FP=$(openssl x509 -in "$TMP" -noout -fingerprint -sha256 | cut -d= -f2)
else
fetch_k https://trust.isle/ca/isle-root.crt "$TMP" \
    || fetch_k https://apt.isle/isle-root.crt "$TMP" \
    || die "cannot fetch the isle CA (is this device on the isle's network? try --core <ip>)"
fi
GOT=$(openssl x509 -in "$TMP" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2)
[ -n "$GOT" ] || die "fetched file is not a certificate"
if [ "$(norm "$GOT")" != "$(norm "$FP")" ]; then
    echo "   expected: $FP"
    echo "   got:      $GOT"
    die "CA FINGERPRINT MISMATCH — refusing to trust. Verify the fingerprint with the isle's operator."
fi
openssl x509 -in "$TMP" -noout -checkend 0 >/dev/null && openssl x509 -in "$TMP" -noout -text | grep -q "CA:TRUE" || die "Invalid or expired CA"
if [ -f /var/lib/isle-retired-roots/roots ] && grep -qxF "$(norm "$GOT")" /var/lib/isle-retired-roots/roots; then
    die "this root belongs to an isle wiped on this device; it is never trusted here again. A new isle has its own root."
fi
ok "fingerprint matches — trusting this isle"
mkdir -p /etc/isle-mesh/ca /usr/local/share/ca-certificates
# install -m: a plain cp of the mktemp file keeps mode 600 —
# root-only, which broke every later unprivileged CA read (econ-core)
install -m 644 "$TMP" /etc/isle-mesh/ca/isle-root.crt
install -m 644 "$TMP" /usr/local/share/ca-certificates/isle-root.crt
update-ca-certificates --fresh >/dev/null 2>&1 && ok "system store: trusted" || die "update-ca-certificates failed"
rm -f "$TMP"

# ---- 2. apt-on-mesh ----
echo
echo "==> 2/4 apt-on-mesh"
KEYRING=/usr/share/keyrings/isle-archive-keyring.gpg
KEY_TMP=$(mktemp)
fetch_ca https://apt.isle/isle-archive-keyring.gpg "$KEY_TMP" \
    || { rm -f "$KEY_TMP"; die "cannot fetch the archive key from authenticated apt.isle"; }
gpg --batch --show-keys "$KEY_TMP" >/dev/null 2>&1 || { rm -f "$KEY_TMP"; die "invalid archive key"; }
install -m 644 "$KEY_TMP" "$KEYRING" || die "cannot install archive key"
rm -f "$KEY_TMP"
ok "archive key trusted over the authenticated Isle channel"

# The apt pin goes in BEFORE any isle source line and before any package is installed: from the isle source
# this device's apt takes isle-* and polari-* packages only, never an operating system package. This script
# runs before the isle CLI exists here, so it carries its own copy of the CLI's apt/isle-mesh.pref
# (test-bootstrap-pin.py fails when the two differ); the CLI package rewrites the same file on install.
PIN_TMP=$(mktemp)
cat > "$PIN_TMP" <<'ISLEPIN'
Explanation: isle-mesh: the isle package source supplies isle and polari packages only.
Explanation: Operating system packages of the offline dependency set are built for one Ubuntu release.
Explanation: From this source they are never a candidate for apt on this device. The isle installer
Explanation: (isle apt install) reads them from their own index, and only for this device's own release.
Explanation: Managed by the isle CLI: isle apt-repo pin check | apply. Do not edit.
Package: isle-* polari-*
Pin: release o=isle-mesh
Pin-Priority: 500

Package: *
Pin: release o=isle-mesh
Pin-Priority: -1
ISLEPIN
install -D -m 644 "$PIN_TMP" /etc/apt/preferences.d/isle-mesh.pref || { rm -f "$PIN_TMP"; die "cannot write the isle apt pin"; }
rm -f "$PIN_TMP"
ok "apt pin written: only isle-* and polari-* packages are taken from the isle source"

if [ "$UPDATE_ONLY" = 1 ]; then
    # Authenticate the metadata, bind it to the reviewed ID, then let signed APT
    # bootstrap only the CLI. The new shared update operation handles the rest.
    META=$(mktemp)
    fetch_ca https://api.polari.isle/api/islemesh/updates "$META" || die "Cannot read authenticated release"
    VERSION=$(python3 - "$META" "$RELEASE" <<'BOOTPY'
import hashlib,json,sys
r=json.load(open(sys.argv[1]))['release']
extras={k:r[k] for k in ('bundles','runtimes') if k in r}
identity={'packages':r['packages'],**extras} if extras else r['packages']
assert r['id']==sys.argv[2]==hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest(),'release mismatch'
p=next(x for x in r['packages'] if x['name']=='isle-mesh-cli')
import re
assert re.fullmatch(r'[0-9A-Za-z.+:~_-]{1,100}',p['version'])
print(p['version'])
BOOTPY
) || die "Release validation failed"
    rm -f "$META"
    printf '%s\n' 'deb [signed-by=/usr/share/keyrings/isle-archive-keyring.gpg] https://apt.isle ./' > /etc/apt/sources.list.d/00-isle-mesh.list
    apt-get update || die "Signed package index refresh failed"
    apt-get --no-remove install -y "isle-mesh-cli=$VERSION" || die "CLI bootstrap failed"
    exec isle update apply "$RELEASE"
fi

# ---- 3. the CLI + the store (runtime rides Depends) ----
echo
echo "==> 3/4 install isle-mesh-cli + Isle App Store"
# Fetch the common transaction helper through the already authenticated Isle
# CA channel. Its package indexes are additionally checked by apt signatures.
APT_INSTALLER=$(mktemp)
trap 'rm -f "$APT_INSTALLER"' EXIT
fetch_ca https://apt.isle/apt-install.sh "$APT_INSTALLER" \
    || die "core has no dependency installer; update/re-publish its local repository"
mkdir -p /etc/polari
printf '%s\n' "$INSTALL_MODE" > /etc/polari/install-mode
bash "$APT_INSTALLER" isle-mesh-cli isle-app-store polari-shell-core \
    || die "install failed from configured local-first package supply"
rm -f "$APT_INSTALLER"
trap - EXIT
ok "CLI + store + shared runtime installed"
isle apt-repo enable || die "could not enable this Isle's signed local source"

# ---- 4. onboard (trust/reach/register/stage) ----
echo
echo "==> 4/4 isle onboard"
if [ "$WANT_HOST" = 1 ]; then
    isle onboard --host
else
    isle onboard
    echo
    echo "   to HOST mesh-apps here later (containers on this device):"
    echo "     sudo isle onboard --host    # agent tier; real join = 'isle join'"
fi

echo
ok "bootstrap done — open 'Isle App Store' from the applications menu"
