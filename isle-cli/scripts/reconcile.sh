#!/bin/bash
# Reconcile existing membership and local name routes; never rejoin/recreate apps.
set -eu
DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if [[ -z "${ISLE_OPERATION_ID:-}" ]]; then
    [[ $# == 0 ]] || { echo "Usage: sudo isle reconcile"; exit 1; }
    exec python3 "$DIR/operations.py" run reconcile apply device
fi
[[ $# == 2 && "$1" == apply && "$2" == device && "${ISLE_OPERATION_ID:-}" =~ ^[a-f0-9]{32}$ ]] || { echo "Invalid reconcile context"; exit 1; }
[[ $EUID == 0 ]] || { echo 'Use sudo isle reconcile'; exit 1; }
python3 "$DIR/member_preflight.py" --repair
python3 "$DIR/legacy_units.py"
# A storage unit file whose text an update changed is rewritten here. The step never stops the reconcile.
python3 "$DIR/storage_units.py" after-update || echo "Storage units were not checked; see: isle storage units check"
# runtime_reconcile.py runs the storage check (storage_gate) before restarting any app that has a storage-bind.json.
python3 "$DIR/runtime_reconcile.py"
python3 "$DIR/provider_reconcile.py"
bash "$DIR/hosts-reconcile.sh"
python3 "$DIR/engine_sync.py"
# The device's update is done at this point. Its capability report goes to the core's backend, which may itself
# have just restarted (release 105: three 12 s timeouts failed a finished update). Wait for it to answer first;
# a report that still does not get through is a warning: the reporting timer sends it again every few minutes.
python3 "$DIR/provider_readiness.py" https://api.polari.isle/api/health --http-only >/dev/null 2>&1 \
    || echo "The core's API did not answer yet; the capability report is tried anyway" >&2
python3 "$DIR/capabilities.py" status --publish https://api.polari.isle --periodic \
    || echo "WARNING: the capability report was not accepted; the update itself is done (isle-resource-report.timer sends it again)" >&2
