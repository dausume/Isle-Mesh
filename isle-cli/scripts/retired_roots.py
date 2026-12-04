#!/usr/bin/env python3
"""Roots of isles this device has wiped: never trusted here again, and found and removed from every store by fingerprint.

A fresh isle gets entirely new certificates, and no secret of the old one may be usable on it, by anyone.  So a wipe
(isle uninstall --everything) writes the old root's SHA-256 fingerprint here before it removes anything; fingerprints
are public, so keeping them reveals nothing.  The folder is outside /etc/isle-mesh and /var/lib/isle-mesh, which the
wipe deletes, and no package owns it, so it outlives the wipe and the fresh install that follows.

    retired_roots.py list                          the retired fingerprints
    retired_roots.py retire <cert>...              add the fingerprints of these certificates (root only)
    retired_roots.py check <cert>                  exit 1 if the certificate is a retired root
    retired_roots.py stores [--remove]             every store of this device that still holds a retired root;
                                                   --remove (root only) takes each one out, then looks again
    retired_roots.py keys <folder>                 the private-key files in an isle state folder
    retired_roots.py shred <folder>                overwrite and remove them (root only)

The stores: the system bundle and its source folder, Docker's certs.d, Firefox's policy folder, and the NSS database
(Chrome, and every Firefox profile) of root and of every person with a home on this machine.  A certificate is found by
what it is, its fingerprint, never by its name, so a copy under another name is found too.

Shredding overwrites the file before removing it.  On a journalling file system or a solid-state disk the old blocks
may survive anyway; the guarantee that holds is the other one: the root is trusted nowhere, so its key opens nothing.
"""
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys

RETIRED = Path('/var/lib/isle-retired-roots/roots')
PEM = re.compile(rb'-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----', re.S)
SECRET_NAMES = ('root_ca_key', 'intermediate_ca_key', 'password')
SECRET_DIRS = ('enrollment', 'release-approval', 'signing')


class Places:
    """Where the stores are; tests point these at a temporary folder."""
    retired = RETIRED
    bundle = Path('/etc/ssl/certs/ca-certificates.crt')
    sources = Path('/usr/local/share/ca-certificates')
    docker = Path('/etc/docker/certs.d')
    firefox = Path('/etc/firefox/policies')

    def run(self, argv, **kw): return subprocess.run(argv, capture_output=True, **kw)

    def homes(self):
        found = {Path(pwd.getpwnam('root').pw_dir)}
        for user in pwd.getpwall():
            if user.pw_uid >= 1000 and user.pw_dir.startswith('/home/') and Path(user.pw_dir).is_dir():
                found.add(Path(user.pw_dir))
        return sorted(found)

    def is_root(self): return os.geteuid() == 0


def norm(fingerprint):
    return re.sub(r'[^0-9A-F]', '', fingerprint.upper())


def fingerprint(pem, places=None):
    """SHA-256 fingerprint of one PEM certificate (bytes), normalised; None when it is not one."""
    places = places or Places()
    done = places.run(['openssl', 'x509', '-noout', '-fingerprint', '-sha256'], input=pem)
    if done.returncode != 0: return None
    return norm(done.stdout.decode(errors='replace').split('=', 1)[-1])


def certificates(data):
    return PEM.findall(data)


def retired(places):
    try:
        return {norm(line) for line in places.retired.read_text().split() if norm(line)}
    except FileNotFoundError:
        return set()


def retire(places, paths):
    if not places.is_root(): raise SystemExit('retiring a root needs sudo')
    have, new = retired(places), []
    for path in paths:
        for pem in certificates(Path(path).read_bytes()):
            fp = fingerprint(pem, places)
            if fp and fp not in have: have.add(fp); new.append(fp)
    places.retired.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    places.retired.write_text(''.join(fp + '\n' for fp in sorted(have)))
    places.retired.chmod(0o644)
    return new


def nss_databases(places):
    import firefox_trust
    for home in places.homes():
        for db in [home / '.pki/nssdb', *firefox_trust.profiles(home)]:
            if (db / 'cert9.db').exists(): yield db


NSS_LINE = re.compile(r'^(.*?)\s{2,}[A-Za-z]*,[A-Za-z]*,[A-Za-z]*\s*$')


def nss_holding(places, db, gone):
    """The nicknames in one NSS database whose certificate is a retired root."""
    listing = places.run(['certutil', '-d', 'sql:%s' % db, '-L'])
    if listing.returncode != 0: return []
    found = []
    for line in listing.stdout.decode(errors='replace').splitlines():
        match = NSS_LINE.match(line)
        if not match or not match.group(1).strip(): continue
        nick = match.group(1).strip()
        pem = places.run(['certutil', '-d', 'sql:%s' % db, '-L', '-n', nick, '-a']).stdout
        if any(fingerprint(p, places) in gone for p in certificates(pem)): found.append(nick)
    return found


def file_holds(places, path, gone):
    try:
        return any(fingerprint(p, places) in gone for p in certificates(path.read_bytes()))
    except OSError:
        return False


def stores(places, gone=None):
    """[(kind, where, detail)] for every store that still holds a retired root."""
    gone = retired(places) if gone is None else gone
    if not gone: return []
    found = []
    if places.bundle.exists() and file_holds(places, places.bundle, gone):
        found.append(('system', places.bundle, 'bundle'))
    for folder, kind in ((places.sources, 'system-source'), (places.firefox, 'firefox')):
        if folder.is_dir():
            found += [(kind, p, '') for p in sorted(folder.rglob('*.crt')) if file_holds(places, p, gone)]
    if places.docker.is_dir():
        found += [('docker', p, '') for p in sorted(places.docker.glob('*/*.crt')) if file_holds(places, p, gone)]
    for db in nss_databases(places):
        found += [('nss', db, nick) for nick in nss_holding(places, db, gone)]
    return found


def remove(places, found):
    """Take each found retired root out of its store.  The system bundle is rebuilt from its sources, never edited."""
    if not places.is_root(): raise SystemExit('removing trust needs sudo')
    rebuild = False
    for kind, where, detail in found:
        if kind == 'nss':
            places.run(['certutil', '-d', 'sql:%s' % where, '-D', '-n', detail])
        elif kind == 'system':
            rebuild = True
        else:
            where.unlink(missing_ok=True); rebuild |= kind == 'system-source'
            if kind == 'docker':
                try: where.parent.rmdir()
                except OSError: pass
            if kind == 'firefox':
                import firefox_trust
                if where.parent == places.firefox: firefox_trust.policy(directory=places.firefox, remove=True)
    if rebuild:
        places.run(['update-ca-certificates', '--fresh'])


def keys(folder):
    """The private-key files of an isle state folder: the CA keys, the signing, enrollment and release-approval
    folders whole, and any other file that holds a private key."""
    folder, found = Path(folder), []
    if not folder.is_dir(): return found
    for path in sorted(folder.rglob('*')):
        if not path.is_file() or path.is_symlink(): continue
        rel = path.relative_to(folder).parts
        if path.name in SECRET_NAMES or any(part in SECRET_DIRS for part in rel[:-1]):
            found.append(path); continue
        try:
            with open(path, 'rb') as handle:
                if b'PRIVATE KEY-----' in handle.read(1 << 20): found.append(path)
        except OSError:
            pass
    return found


def shred(places, folder):
    if not places.is_root(): raise SystemExit('shredding keys needs sudo')
    gone = keys(folder)
    for path in gone:
        if places.run(['shred', '--zero', '--remove', str(path)]).returncode != 0:
            path.unlink(missing_ok=True)
    left = [p for p in gone if p.exists()]
    return gone, left


def main(argv, places=None):
    places = places or Places()
    if not argv: print(__doc__); return 2
    verb, rest = argv[0], argv[1:]
    if verb == 'list':
        for fp in sorted(retired(places)): print(fp)
        return 0
    if verb == 'retire' and rest:
        new = retire(places, rest)
        print('retired: %d new root(s); never trusted on this device again' % len(new) if new else
              'retired: already on the list')
        return 0
    if verb == 'check' and len(rest) == 1:
        pems = certificates(Path(rest[0]).read_bytes())
        if any(fingerprint(p, places) in retired(places) for p in pems):
            print('REFUSED: %s is the root of an isle wiped on this device; it is never trusted here again. A new '
                  'isle has its own root.' % rest[0], file=sys.stderr)
            return 1
        return 0
    if verb == 'stores' and rest in ([], ['--remove']):
        found = stores(places)
        if found and rest:
            remove(places, found); found = stores(places)
        for kind, where, detail in found:
            print('still trusted: %s %s%s' % (kind, where, (' (' + detail + ')') if detail else ''))
        if not found: print('no store on this device trusts a retired root (%d retired)' % len(retired(places)))
        return 1 if found else 0
    if verb == 'keys' and len(rest) == 1:
        for path in keys(rest[0]): print(path)
        return 0
    if verb == 'shred' and len(rest) == 1:
        gone, left = shred(places, rest[0])
        for path in left: print('NOT removed: %s' % path, file=sys.stderr)
        print('shredded %d private-key file(s)' % (len(gone) - len(left)))
        return 1 if left else 0
    print(__doc__); return 2


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main(sys.argv[1:]))
