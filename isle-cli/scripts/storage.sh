#!/usr/bin/env bash
# isle storage <verb> ... — one entry point, three lanes (contract §2.1):
#   journaled operations (root, through operations.py so the dataset lock and journal exist before
#     any side effect): migrate, sync on the hosting device; authorize, mark-migrated, cutover,
#     rollback, recover, accept, reconcile-address, witness on the device the verb names;
#   publisher-side root CLIs under the publication lock, not operations: publish-manifest, gc;
#   core evidence relay (not journaled): relay;  placement view for the backend: view-export [--post];
#   read-only verbs for anyone: list, check, check-path, guard-domain, status, domain-entry, fence-check,
#     placement (prints the record), device list, partition list|check, role list|show (with --isle: what
#     every machine reported to the core's device list), units check, kind list (the kinds of storage and whether this
#     machine has what each needs; with --isle: what every machine reported about it), need list (the distribution needs), association list, slot list|check (the storage
#     slots the apps of this machine declare, and whether each is bound to a partition that is there);
#   this machine's storage records (root, under the records' own lock; no dataset, so not journaled):
#     device register|retire, partition assign|retire, slot declare|bind|unbind (bind makes one folder on the partition);
#   slot ready <app> (read-only: may the app be started with its slots as it is deployed), slot gate|ungate <app> (root: writes
#     or removes the unit isle-app-<app>.service, which stops the app when a partition of its slots goes away and starts it
#     when they are there again; ungate leaves the app as it is);
#   partition create <serial> ...: reads the plan for anyone; with --expect <plan-id>, root: makes a filesystem on a partition that
#     has none, or on a device that has no partition table (this erases it), and records it;
#   partition mount <filesystem-identifier> --at <folder> | partition unmount <filesystem-identifier>: root; writes, starts, stops and
#     removes one systemd mount unit that names the filesystem by its identifier (/etc/fstab is never written);
#   device health <serial>: root; reads the disk's own health report (smartctl) and keeps the result in those records;
#   docker-root status|plan (read-only) | move|finish --expect <plan-id> (root): where this machine's Docker keeps its
#     data; move puts it on the partition with the role container-data (storage_docker_root.py).
#   drive list | survey [--isle] (read-only): each drive's link (SATA, USB, PCIe) and its ceiling in MB/s, drives that share one
#     USB connection, measured speeds, every partition and Docker volume, network links, totals in TB (storage_profile.py);
#   drive measure <drive>|--all [--seconds N]: root; reads the raw drive (never writes) and keeps the speeds in drive-profiles.json.
#   units apply --dataset D: root, journaled (rewrites the dataset's systemd units on the hosting device).
#   units prove --dataset D: root; starts the sync unit now (the sync it starts is the journaled operation).
#   (reconcile.sh runs storage_units.py after-update itself; it is not a verb here.)
set -euo pipefail
here="$(dirname "${BASH_SOURCE[0]}")"
verb="${1:-}"
case "$verb" in
    migrate|sync|authorize|mark-migrated|cutover|rollback|recover|accept|reconcile-address|witness|units-apply)
        if [ -z "${ISLE_OPERATION_ID:-}" ]; then
            exec python3 "$here/operations.py" run storage "$@"
        fi
        case "$verb" in
            migrate) exec python3 "$here/storage_migrate.py" "$@" ;;
            witness) exec python3 "$here/storage_witness.py" "$@" ;;
            units-apply) shift; exec python3 "$here/storage_units.py" apply "$@" ;;
            sync) exec python3 "$here/storage_sync.py" "$@" ;;
            *) exec python3 "$here/storage_core.py" "$@" ;;
        esac ;;
    relay)  # core, root; evidence only (appends local inbound receipts/witnesses, then mark-migrated), so not journaled itself
        exec python3 "$here/storage_core.py" "$@" ;;
    publish-manifest|gc|domain-entry|fence-check|after-publication|view-export)
        exec python3 "$here/storage_placement.py" "$@" ;;
    placement)
        shift; exec python3 "$here/storage_placement.py" status "$@" ;;
    units)  # check: read-only for anyone.  apply: root, journaled under the dataset lock as 'units-apply'
        if [ "${2:-}" = apply ]; then
            shift 2; exec python3 "$here/operations.py" run storage units-apply "$@"
        fi
        case "${2:-}" in check|prove) ;; *) echo "Usage: isle storage units check [--dataset D] | apply --dataset D [--overrides keep|remove] | prove --dataset D" >&2; exit 1 ;; esac
        shift; exec python3 "$here/storage_units.py" "$@" ;;
    drive|survey)  # how fast each drive streams through its link (measure: root, reads only), and everything kept where
        exec python3 "$here/storage_profile.py" "$@" ;;
    device|partition|role|kind|need|association|slot|docker-root)  # what this machine has, by serial and by filesystem identifier, the role of each
        # partition, and the fixed lists a role points at (kind of storage, distribution need, association)
        exec python3 "$here/storage_roles.py" "$@" ;;
    authorize-placement|accept-placement)
        echo "storage: '$verb' is now the journaled operation 'isle storage ${verb%-placement} ...'" >&2; exit 1 ;;
    *)
        exec python3 "$here/storage_cli.py" "$@" ;;
esac
