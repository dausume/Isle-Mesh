#!/usr/bin/env python3
"""isle storage docker-root status | plan | move --expect <plan-id> | finish --expect <plan-id>

Where this machine's Docker keeps its data (its data-root: images, containers, volumes, the swarm state) is a storage
role like the others: the partition that carries the role container-data holds it, in the folder isle-docker at the
root of that partition.  Docker needs a filesystem of this machine (ext4 or xfs, for overlay2), so this is never a
network share; the isle keeps the record of where each machine has it.

  status    where Docker keeps its data now, and whether it is where this machine's record says.
  plan      read-only: what a move would do, what stops while it runs, and the id of that plan.
  move      root, with the id of the plan: reads the machine again and goes on only when the plan is still the same.
            Docker is stopped (every container on this machine stops; with restart policies, and the services of a
            swarm, they start again); its data folder is copied whole (hard links, ACLs, extended attributes, sparse
            files) and the copy checked; daemon.json names the new folder (every other setting kept, the file before it
            kept beside it); a systemd drop-in makes Docker wait for that partition at boot, so it never starts on an
            empty folder; Docker is started and must show the new folder and run again what it ran before.  The old
            folder is renamed, never removed.  When anything fails after Docker stopped, the settings before it are put
            back and Docker started on the old folder, which the copy never changed.
  finish    root, with the id of its own plan: removes the old folder a move left, once the move is checked.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import storage_roles as sr

ROLE = 'container-data'
FOLDER = 'isle-docker'
FILESYSTEMS = ('ext4', 'xfs')
DAEMON = Path('/etc/docker/daemon.json')
DROP_IN = Path('/etc/systemd/system/docker.service.d/isle-data-root.conf')
STATE = Path('/etc/isle-mesh/storage/docker-root.json')
MOVED = '.isle-moved'
PLAN_ID = re.compile(r'[0-9a-f]{64}\Z')
RSYNC = ['rsync', '-aHAXS', '--numeric-ids', '--delete']
USAGE = ('Usage: isle storage docker-root status | isle storage docker-root plan\n'
         '       sudo isle storage docker-root move --expect <plan-id> | sudo isle storage docker-root finish --expect <plan-id>')


class Refused(Exception):
    pass


def plan_id(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _run(io, argv, timeout=60, check=True):
    done = io.run(argv, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        raise Refused('%s did not succeed: %s' % (argv[0] + ' ' + argv[1] if len(argv) > 1 else argv[0],
                                                  (done.stderr or done.stdout or '').strip().splitlines()[-1:] or ''))
    return done


def docker_info(io):
    done = _run(io, ['docker', 'info', '--format', '{{json .}}'], timeout=30, check=False)
    if done.returncode != 0:
        raise Refused('Docker did not answer (is it running, and is this user in the docker group?)')
    info = json.loads(done.stdout)
    return dict(root=info.get('DockerRootDir'), driver=info.get('Driver'),
                swarm=(info.get('Swarm') or {}).get('LocalNodeState') or 'inactive')


def running(io):
    """What runs now, by what starts it again: a swarm task by its service, anything else by its container name."""
    done = _run(io, ['docker', 'ps', '--format', '{{.Names}}\t{{.Label "com.docker.swarm.service.name"}}'], timeout=30)
    out = set()
    for line in done.stdout.splitlines():
        name, _, service = line.partition('\t')
        out.add('service ' + service if service else 'container ' + name)
    return sorted(out)


#: restart policies with which Docker itself starts a container again when Docker starts
COMES_BACK = ('always', 'unless-stopped')


def unfollowed(io):
    """The running containers nothing would start again after Docker restarts: not a swarm task, a restart policy that
    Docker does not act on at its start, and no isle unit that names its compose project and is started by Docker
    (WantedBy docker.service).  The isle's apps run with restart "no" on purpose and their units start them."""
    done = _run(io, ['docker', 'ps', '--format', '{{.ID}}\t{{.Label "com.docker.swarm.service.name"}}'], timeout=30)
    ids = [line.split('\t')[0] for line in done.stdout.splitlines() if line.strip() and not line.partition('\t')[2]]
    if not ids: return []
    done = _run(io, ['docker', 'inspect', '--format', '{{.Name}}\t{{.HostConfig.RestartPolicy.Name}}\t'
                     '{{index .Config.Labels "com.docker.compose.project"}}'] + ids, timeout=30)
    units = []
    for path in sorted(Path(io.unit_dir).glob('isle-*.service')):
        try: text = path.read_text(errors='replace')
        except OSError: continue
        wanted = [l for l in text.splitlines() if l.startswith('WantedBy=') and 'docker.service' in l.split('=', 1)[1].split()]
        if wanted: units.append(text)
    out = []
    for line in done.stdout.splitlines():
        name, policy, project = (line.split('\t') + ['', '', ''])[:3]
        if policy in COMES_BACK: continue
        if project and any(' -p %s ' % project in text for text in units): continue
        out.append(name.lstrip('/'))
    return sorted(out)


def read_daemon(io):
    path = Path(io.daemon)
    try: text = path.read_text()
    except FileNotFoundError: return None, {}
    try: settings = json.loads(text) if text.strip() else {}
    except ValueError: raise Refused('%s is not valid JSON; it is left as it is' % path)
    if not isinstance(settings, dict): raise Refused('%s does not hold settings; it is left as it is' % path)
    return text, settings


def carrier(io):
    """The one partition of this machine that carries the role, mounted whole and writable, on ext4 or xfs."""
    _, _, partitions = sr.survey(io)
    rows = [p for p in partitions if ROLE in p['recordedRoles']]
    if not rows:
        raise Refused('no partition of this machine has the role %s (sudo isle storage partition assign <filesystem-'
                      'identifier> --role %s)' % (ROLE, ROLE))
    if len(rows) > 1:
        raise Refused('more than one partition has the role %s; Docker keeps one data folder' % ROLE)
    row = rows[0]
    if row['roleState'] != 'ok':
        raise Refused('the partition with the role %s is %s' % (ROLE, row['roleState']))
    if not row['wholeMount'] or row['mountedReadOnly']:
        raise Refused('the partition with the role %s is not mounted whole and writable' % ROLE)
    if row.get('filesystem') not in FILESYSTEMS:
        raise Refused('Docker keeps its data on %s; that partition is %s' % (' or '.join(FILESYSTEMS), row.get('filesystem')))
    import storage_kinds
    wrong = storage_kinds.wrong_class([ROLE], row['deviceClass'])
    if wrong: raise Refused(wrong)
    return row


def plan(io):
    """What a move would do, read from the machine.  Raises Refused when it cannot be done."""
    info = docker_info(io)
    if info['driver'] not in ('overlay2',):
        raise Refused('Docker uses the storage driver %s; only overlay2 is moved by this verb' % info['driver'])
    row = carrier(io)
    target = row['wholeMount'].rstrip('/') + '/' + FOLDER
    current = info['root']
    if not current or not current.startswith('/'):
        raise Refused('Docker does not report where its data is')
    if current == target:
        raise Refused('Docker keeps its data at %s already' % target)
    if target.startswith(current.rstrip('/') + '/') or current.startswith(target.rstrip('/') + '/'):
        raise Refused('the new folder and the old one lie inside each other')
    lacking = unfollowed(io)
    if lacking:
        raise Refused('nothing would start %s again once Docker restarts (restart policy "no", and no isle unit that '
                      'follows Docker). Give each its unit first: an App Store app with storage slots: sudo isle storage '
                      'slot gate <app>; a dataset host: sudo isle storage units apply --dataset <dataset>; then plan again'
                      % ', '.join(lacking))
    text, _ = read_daemon(io)
    return dict(current=current, target=target, mount=row['wholeMount'], filesystemUuid=row['filesystemUuid'],
                deviceClass=row['deviceClass'], swarm=info['swarm'], running=running(io),
                daemonSha=hashlib.sha256(text.encode()).hexdigest() if text is not None else None)


def _say_plan(io, p, ident):
    io.say('Docker keeps its data at %s; it would keep it at %s' % (p['current'], p['target']))
    io.say('  on the partition %s (%s, class %s), the one with the role %s' % (p['filesystemUuid'], p['mount'],
                                                                              p['deviceClass'], ROLE))
    io.say('  while it moves, Docker is stopped: %d running %s stop and start again' % (
        len(p['running']), 'thing' if len(p['running']) == 1 else 'things'))
    for item in p['running']: io.say('    ' + item)
    if p['swarm'] == 'active': io.say('  this machine is in a swarm: its node is down while Docker is stopped')
    io.say('  the old folder is renamed %s%s and kept until: sudo isle storage docker-root finish' % (p['current'], MOVED))
    io.say('To do it, type: sudo isle storage docker-root move --expect %s' % ident)


def _wait(io, check, seconds):
    for _ in range(seconds):
        try:
            if check(): return True
        except (Refused, ValueError): pass
        io.sleep(1)
    return False


def _write(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.isle-new')
    tmp.write_text(text); os.chmod(tmp, mode); os.replace(tmp, path)


def move(io, expect):
    p = plan(io)
    ident = plan_id(p)
    if ident != expect:
        raise Refused('the machine is not as that plan read it (the plan now is %s); read it again: '
                      'isle storage docker-root plan' % ident)
    used = int(_run(io, ['du', '-sxb', p['current']], timeout=3600).stdout.split()[0])
    free = io.free(p['mount'])
    if free < used * 1.1:
        raise Refused('the partition has %d bytes free; Docker holds %d' % (free, used))
    target, daemon, drop_in = Path(p['target']), Path(io.daemon), Path(io.drop_in)
    before_text, settings = read_daemon(io)
    backup = daemon.with_name(daemon.name + '.isle-before')
    had_drop_in = drop_in.exists()
    io.say('Stopping Docker (%d running %s)...' % (len(p['running']), 'thing' if len(p['running']) == 1 else 'things'))
    _run(io, ['systemctl', 'stop', 'docker.socket', 'docker.service'], timeout=300)
    try:
        target.mkdir(mode=0o710, exist_ok=True)
        io.say('Copying %s to %s...' % (p['current'], p['target']))
        _run(io, RSYNC + [p['current'].rstrip('/') + '/', p['target'] + '/'], timeout=6 * 3600)
        left = _run(io, RSYNC + ['--dry-run', '--itemize-changes', p['current'].rstrip('/') + '/', p['target'] + '/'],
                    timeout=6 * 3600).stdout.strip()
        if left: raise Refused('the copy differs from the folder after copying (%d entries)' % len(left.splitlines()))
        io.say('[ OK ] the copy holds every entry of the old folder')
        if before_text is not None and not backup.exists(): _write(backup, before_text)
        _write(daemon, json.dumps(dict(settings, **{'data-root': p['target']}), indent=2) + '\n')
        _write(drop_in, '# isle storage docker-root: Docker keeps its data on the partition %s\n[Unit]\n'
                        'RequiresMountsFor=%s\n' % (p['filesystemUuid'], p['mount']))
        _run(io, ['systemctl', 'daemon-reload'])
        _run(io, ['systemctl', 'start', 'docker.service'], timeout=300)
        if not _wait(io, lambda: docker_info(io)['root'] == p['target'], 120):
            raise Refused('Docker did not start on %s' % p['target'])
        missing = []
        def back():
            missing[:] = sorted(set(p['running']) - set(running(io)))
            return not missing
        if not _wait(io, back, 300):
            raise Refused('Docker started on the new folder, but these did not run again: %s' % ', '.join(missing))
    except (Refused, OSError, ValueError, subprocess.SubprocessError) as error:
        io.say('FAILED: %s. Putting the settings before it back and starting Docker on %s...' % (error, p['current']))
        _run(io, ['systemctl', 'stop', 'docker.socket', 'docker.service'], timeout=300, check=False)
        if before_text is None: daemon.unlink(missing_ok=True)
        else: _write(daemon, before_text)
        if not had_drop_in: drop_in.unlink(missing_ok=True)
        _run(io, ['systemctl', 'daemon-reload'], check=False)
        _run(io, ['systemctl', 'start', 'docker.service'], timeout=300, check=False)
        io.say('Docker runs on the old folder again; the copy at %s is left for the next attempt.' % p['target'])
        return 1
    os.rename(p['current'], p['current'] + MOVED)
    _write(Path(io.state), json.dumps(dict(dataRoot=p['target'], filesystemUuid=p['filesystemUuid'], mount=p['mount'],
                                           previous=p['current'], previousKept=p['current'] + MOVED,
                                           movedAt=io.now()), indent=2) + '\n')
    io.say('[ OK ] Docker keeps its data at %s and runs what it ran before.' % p['target'])
    io.say('The old folder is kept at %s%s; when you are satisfied: isle storage docker-root plan, then finish.'
           % (p['current'], MOVED))
    return 0


def finish_plan(io):
    try: state = json.loads(Path(io.state).read_text())
    except (OSError, ValueError): raise Refused('this machine has no record of a Docker move')
    kept = state.get('previousKept')
    if not kept or not Path(kept).is_dir(): raise Refused('no old folder of a move is left')
    if docker_info(io)['root'] != state.get('dataRoot'):
        raise Refused('Docker does not keep its data where the move put it; the old folder is kept')
    return dict(remove=kept, dataRoot=state['dataRoot'], movedAt=state.get('movedAt'))


def finish(io, expect):
    p = finish_plan(io)
    ident = plan_id(p)
    if expect is None:
        io.say('Docker keeps its data at %s since %s.' % (p['dataRoot'], p['movedAt']))
        io.say('The old folder %s would be removed; it cannot be brought back.' % p['remove'])
        io.say('To do it, type: sudo isle storage docker-root finish --expect %s' % ident)
        return 0
    if ident != expect: raise Refused('that is not the plan for this machine now (it is %s)' % ident)
    shutil.rmtree(p['remove'])
    io.say('[ OK ] removed %s' % p['remove'])
    return 0


def status(io):
    info = docker_info(io)
    try: state = json.loads(Path(io.state).read_text())
    except (OSError, ValueError): state = None
    io.say(json.dumps(dict(dataRoot=info['root'], driver=info['driver'], record=state,
                           agrees=(state is None or state.get('dataRoot') == info['root'])), indent=1))
    return 0


def main(io, argv):
    for name, value in (('daemon', DAEMON), ('drop_in', DROP_IN), ('state', STATE)):
        if not hasattr(io, name): setattr(io, name, value)
    if not hasattr(io, 'free'): io.free = lambda path: shutil.disk_usage(path).free
    words = [a for a in argv if a != '--table']
    if words[:1] != ['docker-root'] or len(words) < 2: io.say(USAGE); return 2
    verb, rest = words[1], words[2:]
    expect = rest[1] if len(rest) == 2 and rest[0] == '--expect' else None
    try:
        if verb == 'status' and not rest: return status(io)
        if verb == 'plan' and not rest:
            p = plan(io); _say_plan(io, p, plan_id(p)); return 0
        if verb == 'finish' and (not rest or expect):
            if expect and not io.is_root(): raise Refused('run it with sudo')
            return finish(io, expect)
        if verb == 'move' and expect:
            if not PLAN_ID.match(expect): raise Refused('that is not a plan id')
            if not io.is_root(): raise Refused('run it with sudo')
            return move(io, expect)
    except Refused as error:
        io.say('REFUSED: docker-root %s: %s. Nothing was changed.' % (verb, error))
        return 1
    io.say(USAGE)
    return 2


if __name__ == '__main__':
    sys.exit(main(sr.Io(), sys.argv[1:]))
