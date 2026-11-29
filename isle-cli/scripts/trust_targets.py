#!/usr/bin/env python3
"""What each trust store of a device must hold, worked out from data, so that no plan writes trust of its own.

isle trust keeps every store on the root this device consented to.  Most stores take the root once (the system store,
the browsers).  Docker instead trusts a root per isle name it pulls images from, so it needs the list of those names:
an App Store app answers at <name>.isle, and the kind of storage behind each of its slots says, in storage_kinds.TRUST,
which clients must trust that name.  A new app of a registry kind is trusted by every device the moment its definition
ships with the CLI, with no host list to edit.

    trust_targets.py docker [releases-folder]     the isle names Docker must trust, one per line

Nothing here writes anything.
"""
import json
from pathlib import Path
import re
import sys

import storage_kinds as sk

RELEASES = Path(__file__).resolve().parent.parent / 'releases'
NAME = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def hosts(client, releases=RELEASES):
    """The isle names `client` (a key of storage_kinds.TRUST values, e.g. 'docker') must trust, sorted."""
    found = set()
    for path in sorted(Path(releases).glob('*/release.json')):
        try:
            definition = json.loads(path.read_text())
        except (OSError, ValueError):
            raise ValueError('App definition %s cannot be read, so the trust it needs is not known.' % path)
        name = definition.get('name')
        for slot in definition.get('storageSlots') or []:
            role = slot.get('role')
            if role not in sk.ROLE:
                raise ValueError('App %s has a slot of the unknown role %r.' % (name, role))
            if client in sk.TRUST.get(sk.ROLE[role][0], ()):
                if not (isinstance(name, str) and NAME.fullmatch(name)):
                    raise ValueError('App definition %s has no valid name.' % path)
                found.add(name + '.isle')
    return sorted(found)


def main(argv):
    if not argv or argv[0] != 'docker' or len(argv) > 2:
        raise ValueError('usage: trust_targets.py docker [releases-folder]')
    for host in hosts('docker', Path(argv[1]) if len(argv) == 2 else RELEASES):
        print(host)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
