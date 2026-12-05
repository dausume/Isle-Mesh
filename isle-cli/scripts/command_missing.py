#!/usr/bin/env python3
"""What index.js says after a command the isle CLI on this machine does not have:  command_missing.py <word>...

A command that is new arrives with a release.  A machine that lacks it is either behind the release the isle is on,
or no release that was run carries the command yet (it is only in source, or in a packet that was not run).  This
says which of the two it is, from two facts: the release of the isle CLI that is running, and the release the core
serves.  It reads only; when the core cannot be asked it says so and stops.  It never fails the caller: exit 0.
"""
import re
import subprocess
import sys
from pathlib import Path

import release_devices as rd

INDEX = Path(__file__).resolve().parent.parent / 'index.js'
WORD = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z')
ASK_SECONDS = 6          # this follows an error the person is waiting on


class Io(rd.Io):
    index = INDEX

    def say(self, line=''): print(line, file=sys.stderr)


def own_package(io):
    """(package, version) of the installed package this isle CLI's files belong to, or (None, None): a source folder."""
    try:
        owner = io.run(['dpkg-query', '-S', str(io.index)], capture_output=True, text=True, timeout=8)
        name = owner.stdout.split(':', 1)[0].strip() if owner.returncode == 0 else ''
        if not rd.PACKAGE.match(name): return None, None
        done = io.run(['dpkg-query', '-W', '-f', '${Version}', name], capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError): return None, None
    version = done.stdout.strip()
    return (name, version) if done.returncode == 0 and rd.VERSION.match(version) else (None, None)


def note(io, words):
    words = [w for w in words if isinstance(w, str) and WORD.match(w)][:3]
    lines = ["'isle %s' is not a command of the isle CLI on this machine." % ' '.join(words) if words
             else 'That is not a command of the isle CLI on this machine.']
    name, version = own_package(io)
    mine = rd.release_number(version)
    if name is None:
        lines.append('  This machine: this isle CLI runs from a source folder, not from an installed package.')
    else:
        lines.append('  This machine: %s (%s %s).' % ('release %d' % mine if mine is not None else 'a release with no number', name, version))
    try: release = rd.published(io, timeout=ASK_SECONDS)
    except ValueError:
        lines.append('  The isle:     the release it is on cannot be read from this machine.')
        lines.append('  A new command arrives with a release. What every machine has: isle release devices --table')
        return lines
    theirs = release['release']
    lines.append('  The isle:     %s is the newest release that was run.' % ('release %d' % theirs if theirs is not None else 'a release with no number'))
    if mine is not None and theirs is not None and mine < theirs:
        lines.append('  This machine is behind. If the command is new, release %d brings it; a member takes a release on its' % theirs)
        lines.append('  own timer (isle release status).')
    elif name is not None:
        lines.append('  No release that was run on this isle has this command. If it is new, it arrives with the release')
        lines.append('  that carries it, once that release is run on the core.')
    lines.append('  What every machine has: isle release devices --table')
    return lines


if __name__ == '__main__':
    try:
        io = Io()
        for line in note(io, sys.argv[1:]): io.say(line)
    except Exception:          # an explanation must never turn into a second error
        pass
    sys.exit(0)
