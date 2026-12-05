#!/usr/bin/env python3
"""isle release devices [--table]: the release the isle is on, and what every machine of the isle has installed.

Read-only, for anyone, on any machine.  Two things the core already keeps, put side by side:
  the published release      https://api.polari.isle/api/islemesh/updates   (its packages and their versions)
  what each machine reported the fact isle.package_versions in the core's device list (capabilities.py writes it
                             from dpkg-query; another machine wrote each value, so each one is checked here)

A machine has the same isle commands as the others when it has the published packages.  Per machine, one state:
  current        every package the release asks of it is installed at the published version
  behind         its isle CLI is of an older release than the published one
  ahead          its isle CLI is of a newer release than the published one
  differs        the same release number, but a package is missing or at another version
  quiet          it reported, but not within the last hour: what it has now is not known
  away           not heard from for more than 7 days: listed, not counted
  not reported   no package versions from it (an isle CLI older than this fact, or no report yet)
Exit 0 when every counted machine is current, 1 otherwise, 2 for a usage error.
"""
import json
import re
import subprocess
import sys
from datetime import datetime, timezone

import storage_isle

USAGE = 'usage: isle release devices [--table]'
FACT = 'isle.package_versions'
CLI = 'isle-mesh-cli'
COMBINED = ('polari-complete-offline', 'polari-complete')      # a combined package carries the isle CLI's files
PACKAGE = re.compile(r'[a-z0-9][a-z0-9+.-]{0,99}\Z')
VERSION = re.compile(r'[0-9A-Za-z.+:~_-]{1,100}\Z')
RELEASE = re.compile(r'\+release([0-9]{1,6})\Z')
QUIET_AFTER = 3600            # a machine that is on reports every few minutes
AWAY_AFTER = 7 * 86400
COUNTED_WRONG = ('behind', 'ahead', 'differs', 'quiet', 'not reported')


class Io:
    """Everything that touches this machine; a test replaces it."""
    run = staticmethod(subprocess.run)

    def now(self): return datetime.now(timezone.utc)
    def say(self, line=''): print(line)


def release_number(version):
    found = RELEASE.search(version) if isinstance(version, str) else None
    return int(found.group(1)) if found else None


def _versions(value):
    """{package: version} with every name and version checked, or None."""
    if not isinstance(value, dict): return None
    if not all(isinstance(k, str) and PACKAGE.match(k) and isinstance(v, str) and VERSION.match(v) for k, v in value.items()):
        return None
    return dict(value)


def cli_package(packages):
    """The package that carries the isle CLI among these: (name, version), or (None, None)."""
    for name in COMBINED + (CLI,):
        if packages.get(name): return name, packages[name]
    return None, None


def published(io, timeout=20):
    """The release the core serves: packages and combined packages by name, and when it was published.  ValueError when unreadable."""
    for resolve in (None, 'api.polari.isle:443:127.0.0.1'):       # the second try is the core asking itself
        cmd = ['curl', '-sf', '--max-time', str(timeout), '--max-redirs', '0', '--cacert', storage_isle.CA_FILE, '--capath', '/nonexistent']
        if resolve: cmd += ['--resolve', resolve]
        try: done = io.run(cmd + [storage_isle.API + '/api/islemesh/updates'], capture_output=True, text=True, timeout=timeout + 5)
        except (OSError, subprocess.SubprocessError): continue
        if done.returncode: continue
        try: release = json.loads(done.stdout)['release']
        except (ValueError, KeyError, TypeError): break
        if not isinstance(release, dict): break       # null: the core has published no release yet
        def named(rows):
            if not all(isinstance(r, dict) for r in rows): return None
            return _versions({r.get('name'): r.get('version') for r in rows})
        packages = named(release['packages']) if isinstance(release.get('packages'), list) else None
        bundles = release.get('bundles', {})
        bundles = named(list(bundles.values())) if isinstance(bundles, dict) else None
        if not packages or bundles is None: break
        when = release.get('publishedAt')
        return dict(packages=packages, bundles=bundles, publishedAt=when if isinstance(when, str) and len(when) <= 40 else None,
                    release=release_number(packages.get(CLI)))
    raise ValueError('The published release of the isle cannot be read from this machine.')


def expected(installed, release):
    """The packages the release asks of a machine that has these installed (update.py selected_packages, the backend's selectedPackages)."""
    chosen = {name: version for name, version in release['bundles'].items() if installed.get(name)}
    return chosen or release['packages']


def _reported(device):
    """(packages, seconds since the epoch of the report) from one row of the device list, or (None, None)."""
    evidence = device.get('capability_evidence')
    facts = evidence.get('facts') if isinstance(evidence, dict) else None
    fact = facts.get(FACT) if isinstance(facts, dict) else None
    if not isinstance(fact, dict) or fact.get('status') != 'observed' or not isinstance(fact.get('value'), str): return None, None
    try:
        packages = _versions(json.loads(fact['value']))
        at = datetime.fromisoformat(fact.get('observed_at'))
    except (ValueError, TypeError): return None, None
    if packages is None or at.tzinfo is None: return None, None
    return packages, at.timestamp()


def rows(listing, release, now):
    """The core's device list -> one row per machine in name order."""
    out = []
    for device in listing:
        name = device.get('name')
        if device.get('is_mock') or not isinstance(name, str) or not storage_isle.DEVICE.match(name): continue
        packages, at = _reported(device)
        row = dict(device=name, cliPackage=None, cliVersion=None, release=None, reportedSecondsAgo=None, state='not reported', differences=[])
        if packages is not None:
            row['cliPackage'], row['cliVersion'] = cli_package(packages)
            row['release'] = release_number(row['cliVersion'])
            age = row['reportedSecondsAgo'] = max(0, int(now.timestamp() - at))
            want = expected(packages, release)
            row['differences'] = [dict(package=p, installed=packages.get(p), published=v) for p, v in sorted(want.items()) if packages.get(p) != v]
            asked = release_number(cli_package(want)[1])
            if age > AWAY_AFTER: row['state'] = 'away'
            elif age > QUIET_AFTER: row['state'] = 'quiet'
            elif not row['differences']: row['state'] = 'current'
            elif row['release'] is not None and asked is not None and row['release'] != asked:
                row['state'] = 'behind' if row['release'] < asked else 'ahead'
            else: row['state'] = 'differs'
        out.append(row)
    return sorted(out, key=lambda r: r['device'])


def same_commands(found):
    counted = [r for r in found if r['state'] != 'away']
    return bool(counted) and all(r['state'] == 'current' for r in counted)


def _table(head, body):
    widths = [max(len(str(line[i])) for line in [head] + body) for i in range(len(head))]
    return '\n'.join('  '.join(str(cell).ljust(widths[i]) for i, cell in enumerate(line)).rstrip() for line in [head] + body)


def _names(found, state): return ', '.join(r['device'] for r in found if r['state'] == state)


def say_table(io, release, found):
    number = 'release %d' % release['release'] if release['release'] is not None else 'a release with no number'
    io.say('The isle is on %s%s.' % (number, ', published %s UTC' % release['publishedAt'][:16].replace('T', ' ') if release['publishedAt'] else ''))
    if not found:
        io.say('The device list of the core has no machine.')
        return
    io.say(_table(('DEVICE', 'RELEASE', 'ISLE CLI', 'REPORTED', 'STATE'),
                  [(r['device'], r['release'] if r['release'] is not None else '-',
                    '%s %s' % (r['cliPackage'], r['cliVersion']) if r['cliPackage'] else '-',
                    storage_isle._age(r['reportedSecondsAgo']) if r['reportedSecondsAgo'] is not None else '-', r['state']) for r in found]))
    for r in found:
        if r['state'] in ('behind', 'ahead', 'differs'):
            for d in r['differences']:
                io.say('  %s: %s is %s, the release has %s' % (r['device'], d['package'], d['installed'] or 'not installed', d['published']))
    if same_commands(found):
        io.say('Every machine that reports has the published release: the same isle commands on each.')
    if _names(found, 'behind'):
        io.say('Behind: %s. A member takes a release on its own timer; on that machine: isle release status' % _names(found, 'behind'))
    if _names(found, 'ahead'): io.say('Ahead of the published release: %s.' % _names(found, 'ahead'))
    if _names(found, 'differs'): io.say('Another package version than the release has: %s.' % _names(found, 'differs'))
    if _names(found, 'quiet'): io.say('Not heard from for over an hour, so what it has now is not known: %s.' % _names(found, 'quiet'))
    if _names(found, 'not reported'):
        io.say('No package versions reported (an isle CLI older than this view, or no report yet): %s.' % _names(found, 'not reported'))
    if _names(found, 'away'): io.say('Not counted, not heard from for over 7 days: %s.' % _names(found, 'away'))


def main(io, argv):
    plain = '--table' in argv
    if [a for a in argv if a != '--table']:
        io.say(USAGE)
        return 2
    try:
        release = published(io)
        found = rows(storage_isle.device_list(io), release, io.now())
    except ValueError as exc:
        if plain: io.say(str(exc))
        else: io.say(json.dumps(dict(ok=False, evaluatedAt=io.now().isoformat(), operation='release.devices', readOnly=True, error=str(exc))))
        return 1
    ok = same_commands(found)
    if plain: say_table(io, release, found)
    else:
        io.say(json.dumps(dict(ok=ok, evaluatedAt=io.now().isoformat(), operation='release.devices', readOnly=True,
                               result=dict(published=release, devices=found, sameCommands=ok))))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main(Io(), sys.argv[1:]))
