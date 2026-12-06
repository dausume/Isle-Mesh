#!/usr/bin/env python3
"""isle devices retire <name> [--yes]: take one machine out of the core's device list.

For a machine that left the isle, or one that reported under a name it no longer has.  The core already has the door:
POST https://api.polari.isle/api/islemesh/ingest/device with {device, retire: true} drops the machine's row and every
row that is attributed to it (its registry, fragments, capabilities, profiles) and writes a receipt; receipts of
earlier reports stay, they are history.  This verb is the way to ask it, with a look first.

Without --yes it shows the row and changes nothing.  It refuses (exit 1) when:
  the core lists no machine of that name               (the names it does list are shown)
  the name is the one this machine itself has          (a machine that is on reports itself again)
  the machine was heard from within the last hour      (it is on: it would be listed again at its next report)
Nothing on any machine is touched: no file, no package, no certificate, no DNS name.  Any machine of the isle may ask;
no root is needed.  TLS is verified against the isle root.
Exit 0 when the row is gone (or, without --yes, when it could be removed), 1 for a refusal or a failure, 2 for usage.
"""
import json
import subprocess
import sys
from datetime import datetime, timezone

import names
import storage_isle

USAGE = 'usage: isle devices retire <name> [--yes]'
ON_WITHIN = 3600              # a machine that is on reports every few minutes


class Io:
    """Everything that touches this machine or the core; a test replaces it."""
    run = staticmethod(subprocess.run)

    def now(self): return datetime.now(timezone.utc)
    def say(self, line=''): print(line)
    def this_device(self): return names.current_device()


def heard(row, now):
    """Seconds since the core last heard from the machine of this row, or None when the row does not say."""
    try:
        at = datetime.fromisoformat(row.get('last_seen') or '')
    except (ValueError, TypeError):
        return None
    if at.tzinfo is None: at = at.replace(tzinfo=timezone.utc)
    return max(0, int((now - at).total_seconds()))


def ago(seconds):
    if seconds is None: return 'the core does not say when it last heard from it'
    for size, word in ((86400, 'day'), (3600, 'hour'), (60, 'minute')):
        if seconds >= size:
            count = seconds // size
            return 'last heard from %d %s%s ago' % (count, word, '' if count == 1 else 's')
    return 'last heard from less than a minute ago'


def ask(io, name, timeout=20):
    """Post the retirement.  (True, removed?) or (False, why)."""
    body = json.dumps(dict(device=name, retire=True))
    why = 'the core could not be reached from this machine'
    for resolve in (None, 'api.polari.isle:443:127.0.0.1'):       # the second try is the core asking itself
        cmd = ['curl', '-s', '--max-time', str(timeout), '--max-redirs', '0', '--cacert', storage_isle.CA_FILE, '--capath', '/nonexistent',
               '--write-out', '\n%{http_code}', '-X', 'POST', '-H', 'Content-Type: application/json', '--data-binary', body]
        if resolve: cmd += ['--resolve', resolve]
        try: done = io.run(cmd + [storage_isle.API + '/api/islemesh/ingest/device'], capture_output=True, text=True, timeout=timeout + 5)
        except (OSError, subprocess.SubprocessError): continue
        if done.returncode: continue
        text, _, status = done.stdout.rpartition('\n')
        try: answer = json.loads(text)
        except ValueError: answer = None
        if not isinstance(answer, dict):
            return False, 'the core answered %s with no words' % (status.strip() or 'nothing')
        if answer.get('ok') is True and status.strip() == '200':
            return True, bool(answer.get('retired'))
        return False, 'the core answered %s: %s' % (status.strip(), str(answer.get('error') or 'no words')[:300])
    return False, why


def main(io, argv):
    yes = '--yes' in argv
    rest = [a for a in argv if a != '--yes']
    if len(rest) != 1 or rest[0].startswith('-') or not 0 < len(rest[0]) <= 253 or not rest[0].isprintable() or ' ' in rest[0]:
        io.say(USAGE)
        return 2
    name = rest[0]
    try:
        listing = storage_isle.device_list(io)
    except ValueError as exc:
        io.say('%s Nothing was changed.' % exc)
        return 1
    listed = sorted(str(d.get('name')) for d in listing if d.get('name'))
    found = [d for d in listing if d.get('name') == name]
    if not found:
        io.say('The isle lists no machine named %s. It lists: %s. Nothing was changed.' % (name, ', '.join(listed) or 'none'))
        return 1
    try: here = io.this_device()
    except (ValueError, OSError): here = None
    if here == name:
        io.say('%s is this machine. A machine that is on reports itself again; to take a machine off the isle, use isle uninstall on it. '
               'Nothing was changed.' % name)
        return 1
    seconds = heard(found[0], io.now())
    if seconds is not None and seconds < ON_WITHIN:
        io.say('%s is on (%s): it would be listed again at its next report. Nothing was changed.' % (name, ago(seconds)))
        return 1
    io.say('%s: in the device list of the isle, %s.' % (name, ago(seconds)))
    if not yes:
        io.say('Retiring it removes its row and every row attributed to it from the core (what it hosted, its capabilities, its '
               'profiles). Receipts of its earlier reports stay. Nothing on any machine is touched.')
        io.say('Nothing was changed. To retire it: isle devices retire %s --yes' % name)
        return 0
    ok, result = ask(io, name)
    if not ok:
        io.say('%s was NOT retired: %s.' % (name, result))
        return 1
    try:
        left = any(d.get('name') == name for d in storage_isle.device_list(io))
    except ValueError:
        io.say('The core accepted it, but the device list could not be read back: look with isle release devices --table.')
        return 1
    if left:
        io.say('The core accepted it, but %s is still in the device list. It may have reported in between.' % name)
        return 1
    io.say('%s is retired: the core no longer lists it%s.' % (name, '' if result else ' (it held no row of it any more)'))
    return 0


if __name__ == '__main__':
    sys.exit(main(Io(), sys.argv[1:]))
