#!/usr/bin/env python3
"""How long each wait of a deploy or a release run may take: one place, so the deploy, its verify and the release run
never disagree (release 105 failed on a 300 s health wait while the release step itself allowed 600 s + 45 s a module).

Every number here is a floor. A release run raises a wait to three times the longest that same step took in the run
records this core already keeps (measured_limit), so a slower device or a bigger release does not need a new constant."""
import json
from datetime import datetime
from pathlib import Path

# A Polari instance prepares every switched-on module before it answers as online. Measured 2026-12-18 on 4 CPUs:
# 6 modules 60 s, 27 modules 350 s, 40 modules 875 s; 600 s + 45 s a module leaves about twice that.
READINESS_BASE = 600
READINESS_PER_MODULE = 45
# The core publishes a member's names from its DNS pass, every 120 s; two passes and the answer reaching the resolver.
DNS_WAIT = 300
# measured_limit: the margin over the longest recorded time of the same step
MEASURED_MARGIN = 3


def readiness_limit(modules=0):
    """Seconds an instance with that many modules may take to answer as online (modules: a count or a list/csv)."""
    if isinstance(modules, str) and modules.strip().isdigit(): modules = int(modules)
    elif isinstance(modules, str): modules = len([m for m in modules.split(',') if m.strip()])
    elif not isinstance(modules, int): modules = len(list(modules))
    return READINESS_BASE + READINESS_PER_MODULE * max(0, modules)


def _seconds(entry):
    try:
        start = datetime.fromisoformat(entry['startedAt']); end = datetime.fromisoformat(entry['finishedAt'])
        return (end - start).total_seconds()
    except (KeyError, TypeError, ValueError): return None


def measured(runs_dir, match):
    """The longest time a finished step took in the run records under runs_dir, for entries where match(entry) holds."""
    longest = None
    for path in Path(runs_dir).glob('*/receipt.json'):
        try:
            record = json.loads(path.read_text())
            steps = list(record.get('steps', [])) + list(record.get('members', []))
        except (OSError, ValueError, AttributeError): continue
        for entry in steps:
            if not isinstance(entry, dict) or entry.get('state') != 'done' or not match(entry): continue
            s = _seconds(entry)
            if s is not None and s > 0 and (longest is None or s > longest): longest = s
    return longest


def measured_limit(runs_dir, match, floor):
    """floor, or MEASURED_MARGIN times the longest recorded time of the step if that is more."""
    longest = measured(runs_dir, match)
    return max(int(floor), int(MEASURED_MARGIN * longest)) if longest else int(floor)


if __name__ == '__main__':
    import sys
    if sys.argv[1:2] == ['readiness']: print(readiness_limit(sys.argv[2] if len(sys.argv) > 2 else 0))
    elif sys.argv[1:2] == ['dns']: print(DNS_WAIT)
    else: print('usage: wait_limits.py readiness [modules-csv|count] | dns', file=sys.stderr); sys.exit(2)
