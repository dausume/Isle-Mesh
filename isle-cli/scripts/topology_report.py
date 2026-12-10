#!/usr/bin/env python3
"""The device tells the core's Polari topology what it actually runs (a TopologyObservation), so the topology can
compare what is planned with what runs.

The same observation `pol topology report` makes by hand: the containers of this device (name, state, image, compose
or swarm service) and its swarm stacks, posted to <api>/api/topology/observe under the device's saved Isle name.
It runs with the device report (isle-resource-report.service: right after every release step, then every two
minutes), and posts only when it is worth a row, because every post is one stored row:

  - not while containers are still coming up: a container that is created, restarting or removing, or whose health
    check is still starting, means the device has not settled; the next run looks again
  - only when what runs differs from the last accepted post, or that post is older than ISLE_TOPOLOGY_REPORT_MAX_AGE_S
    (default 21600 s, six hours: a heartbeat that says the device is still there)

So after an update the report lands once the containers have settled, without anyone typing it.

Knobs (environment): ISLE_TOPOLOGY_REPORT_MAX_AGE_S (seconds; 0 = post every settled run),
ISLE_TOPOLOGY_REPORT=off (post nothing). Verified TLS only, no credentials, no insecure fallback.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

STATE = Path('/var/lib/isle-mesh/topology-report.json')
UNSETTLED_STATES = ('created', 'restarting', 'removing')
TRANSIENT_CURL = (6, 7, 16, 18, 28, 35, 52, 55, 56)
PS_FORMAT = ('{{.Names}}\t{{.State}}\t{{.Image}}\t{{.Label "com.docker.compose.service"}}'
             '{{.Label "com.docker.swarm.service.name"}}\t{{.Status}}')


def run(args, timeout=15):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, '', str(exc)


def observe(runner=run):
    """-> (services, stacks, unsettled names) of this device; None when Docker does not answer."""
    code, out, _err = runner(['docker', 'ps', '--format', PS_FORMAT])
    if code:
        return None
    services, unsettled = [], []
    for line in out.splitlines():
        if not line.strip():
            continue
        p = line.split('\t') + [''] * 5
        services.append({'name': p[0], 'state': p[1], 'image': p[2], 'service': p[3].split('_')[-1]})
        if p[1] in UNSETTLED_STATES or '(health: starting)' in p[4]:
            unsettled.append(p[0])
    code, out, _err = runner(['docker', 'stack', 'ls', '--format', '{{.Name}}'])
    stacks = [{'name': s} for s in out.splitlines() if s.strip()] if not code else []
    return sorted(services, key=lambda s: s['name']), stacks, unsettled


def signature(services, stacks):
    return hashlib.sha256(json.dumps([services, stacks], sort_keys=True).encode()).hexdigest()


def due(last, sig, now, max_age):
    """-> the reason to post, or '' when the last accepted post still says the same."""
    if not last or last.get('signature') != sig:
        return 'what runs changed'
    try:
        age = (now - datetime.fromisoformat(last['postedAt'])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return 'no readable time of the last post'
    return 'heartbeat (last post %d s ago)' % age if age >= max_age else ''


def post(api, body, runner=None):
    """-> (accepted, curl exit, http status, detail)."""
    args = ['curl', '--http1.1', '--fail', '--silent', '--show-error', '--connect-timeout', '5', '--max-time', '12',
            '--retry', '2', '--retry-delay', '2', '--retry-max-time', '40', '--retry-connrefused',
            '--write-out', '\n%{http_code}', '-H', 'Content-Type: application/json', '--data-binary', '@-',
            api + '/api/topology/observe']
    try:
        r = (runner or subprocess.run)(args, input=body, text=True, capture_output=True)
    except OSError as exc:
        return False, 1, '0', str(exc)
    payload, sep, http = r.stdout.rpartition('\n')
    if not sep or not http.isdigit():
        payload, http = r.stdout, '0'
    try:
        ok = json.loads(payload).get('ok') is True
    except (ValueError, AttributeError):
        ok = False
    return ok, r.returncode, http, (r.stderr.strip() or payload[:300])


def main(argv=None, env=None, runner=run, poster=None, state=STATE, now=None, device=None):
    env = os.environ if env is None else env
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--publish', required=True, help='HTTPS .isle API origin of the core')
    ap.add_argument('--periodic', action='store_true', help='a transient failure is logged, not a failed unit')
    ap.add_argument('--device')
    a = ap.parse_args(argv)
    if (env.get('ISLE_TOPOLOGY_REPORT') or '').strip() == 'off':
        print('Topology report: ISLE_TOPOLOGY_REPORT=off, nothing posted')
        return 0
    if not re.fullmatch(r'https://[a-z0-9][a-z0-9.-]*\.isle(?::[0-9]+)?', a.publish):
        ap.error('publish requires an HTTPS .isle API origin')
    if device is None:
        from names import current_device
        device = a.device or current_device()
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', device or ''):
        ap.error('device must be an explicit canonical name')
    seen = observe(runner)
    if seen is None:
        print('Topology report: Docker did not answer; next run looks again', file=sys.stderr)
        return 0 if a.periodic else 1
    services, stacks, unsettled = seen
    if unsettled:
        print('Topology report: waiting for %d container(s) to settle (%s); next run looks again'
              % (len(unsettled), ', '.join(unsettled[:5])))
        return 0
    now = now or datetime.now(timezone.utc)
    sig = signature(services, stacks)
    try:
        last = json.loads(Path(state).read_text())
    except (OSError, ValueError):
        last = None
    why = due(last, sig, now, float(env.get('ISLE_TOPOLOGY_REPORT_MAX_AGE_S') or 21600))
    if not why:
        return 0
    body = json.dumps({'node': device, 'services': services, 'stacks': stacks,
                       'observed_at': now.isoformat(), 'source': 'isle topology report'})
    ok, code, http, detail = (poster or post)(a.publish, body)
    if not ok:
        print('Topology report not accepted (%s): %s' % (http, detail), file=sys.stderr)
        if a.periodic and (code in TRANSIENT_CURL or code == 22 and (http in ('408', '429') or http.startswith('5'))):
            return 0
        return 1
    try:
        Path(state).parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(state) + '.tmp')
        tmp.write_text(json.dumps({'signature': sig, 'postedAt': now.isoformat(), 'services': len(services)}))
        os.replace(tmp, state)
    except OSError as exc:
        print('Topology report posted, but its record was not kept (%s): the next run posts again' % exc,
              file=sys.stderr)
    print('Topology report accepted for %s: %d container(s), %s' % (device, len(services), why))
    return 0


if __name__ == '__main__':
    sys.exit(main())
