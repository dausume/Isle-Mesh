#!/usr/bin/env python3
"""isle storage docker-root: plan, move (copy, check, settings, boot wait, the same things running again), the putting
back of everything when Docker does not come back, finish, and the refusals.  A stand-in machine: Docker, systemctl and
the partitions are simulated; the copy is a real rsync between temporary folders."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import storage_docker_root as dr  # noqa: E402
import storage_roles as sr  # noqa: E402


class Done:
    def __init__(self, code=0, out='', err=''): self.returncode, self.stdout, self.stderr = code, out, err


class Machine:
    """A stand-in for this machine: what Docker reports follows daemon.json when Docker starts."""
    def __init__(self, base):
        self.base = base
        self.default = str(base / 'var-lib-docker')
        self.root, self.up, self.calls, self.started = self.default, True, [], False
        self.running = ['container prf-proxy', 'service isle_backend']
        self.after_start = None                      # what runs after a start; None: the same as before
        self.policies = {}                           # container name -> (restart policy, compose project)
        self.units = base / 'etc/systemd/system'; self.units.mkdir(parents=True)
        self.daemon, self.drop_in, self.state = base / 'etc/docker/daemon.json', base / 'etc/drop-in.conf', base / 'state.json'
        self.partitions = []
        self.root_user, self.free_bytes = True, 10 ** 12
        Path(self.default, 'overlay2/abc').mkdir(parents=True)
        Path(self.default, 'overlay2/abc/layer').write_text('layer data')
        os.link(Path(self.default, 'overlay2/abc/layer'), Path(self.default, 'overlay2/abc/hard'))
        Path(self.default, 'swarm').mkdir(); Path(self.default, 'swarm/state.json').write_text('{}')

    def run(self, argv, **_):
        self.calls.append(' '.join(argv))
        if argv[:2] == ['docker', 'info']:
            return Done(0, json.dumps(dict(DockerRootDir=self.root, Driver='overlay2',
                                           Swarm=dict(LocalNodeState='active')))) if self.up else Done(1, '', 'down')
        if argv[:2] == ['docker', 'ps']:
            if not self.up: return Done(1)
            now = self.after_start if self.started and self.after_start is not None else self.running
            return Done(0, '\n'.join(i.split(' ', 1)[1] + '\t' if i.startswith('container') else
                                     'isle_backend.1.xyz\t' + i.split(' ', 1)[1] for i in now))
        if argv[:2] == ['docker', 'inspect']:
            return Done(0, '\n'.join('/%s\t%s\t%s' % ((name,) + self.policies.get(name, ('unless-stopped', '')))
                                     for name in argv[4:]))
        if argv[:2] == ['systemctl', 'stop']: self.up = False; return Done()
        if argv[:2] == ['systemctl', 'start']:
            settings = json.loads(self.daemon.read_text()) if self.daemon.exists() else {}
            self.root, self.up = settings.get('data-root', self.default), True
            self.started = 'data-root' in settings        # only a start on the new folder runs less
            return Done()
        if argv[:1] == ['systemctl']: return Done()
        if argv[:1] in (['du'], ['rsync']): return subprocess.run(argv, capture_output=True, text=True)
        raise AssertionError('unexpected command: %s' % argv)


class Io:
    def __init__(self, machine):
        self.m, self.lines = machine, []
        self.run = machine.run
        self.daemon, self.drop_in, self.state = machine.daemon, machine.drop_in, machine.state
        self.unit_dir = machine.units
    def free(self, path): return self.m.free_bytes
    def is_root(self): return self.m.root_user
    def sleep(self, seconds): pass
    def now(self): return '2026-11-29T00:00:00+00:00'
    def say(self, line=''): self.lines.append(line)


def partition(mount, **changes):
    row = dict(recordedRoles=['container-data'], roleState='ok', wholeMount=str(mount), mountedReadOnly=False,
               filesystem='ext4', deviceClass='fixed', filesystemUuid='3bd28d7c-0000-4000-8000-000000000001')
    row.update(changes)
    return row


class DockerRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); base = Path(self.tmp.name)
        self.m = Machine(base); self.io = Io(self.m)
        self.mount = base / 'mnt-pol-ssd'; self.mount.mkdir()
        self.m.partitions = [partition(self.mount)]
        self.survey = sr.survey
        sr.survey = lambda io: ({}, [], self.m.partitions)
        self.target = str(self.mount / 'isle-docker')

    def tearDown(self):
        sr.survey = self.survey; self.tmp.cleanup()

    def call(self, *words):
        self.io.lines = []
        return dr.main(self.io, ['docker-root', *words])

    def planned(self):
        self.assertEqual(self.call('plan'), 0)
        return self.io.lines[-1].split()[-1]

    def test_the_plan_says_what_stops_and_changes_nothing(self):
        ident = self.planned()
        text = '\n'.join(self.io.lines)
        self.assertIn(self.target, text); self.assertIn('2 running things stop', text)
        self.assertIn('service isle_backend', text); self.assertIn('in a swarm', text)
        self.assertRegex(ident, r'^[0-9a-f]{64}$')
        self.assertFalse(any(c.startswith('systemctl') for c in self.m.calls))

    def test_the_move(self):
        self.m.daemon.parent.mkdir(parents=True); self.m.daemon.write_text('{"log-driver": "journald"}')
        self.assertEqual(self.call('move', '--expect', self.planned()), 0, self.io.lines)
        new = Path(self.target)
        self.assertEqual((new / 'overlay2/abc/layer').read_text(), 'layer data')
        self.assertEqual(os.stat(new / 'overlay2/abc/layer').st_ino, os.stat(new / 'overlay2/abc/hard').st_ino)  # hard link kept
        self.assertTrue((new / 'swarm/state.json').exists())
        self.assertEqual(json.loads(self.m.daemon.read_text()), {'log-driver': 'journald', 'data-root': self.target})
        self.assertEqual(json.loads(self.m.daemon.with_name('daemon.json.isle-before').read_text()), {'log-driver': 'journald'})
        self.assertIn('RequiresMountsFor=%s' % self.mount, self.m.drop_in.read_text())
        self.assertFalse(Path(self.m.default).exists()); self.assertTrue(Path(self.m.default + dr.MOVED).is_dir())
        self.assertEqual(json.loads(self.m.state.read_text())['dataRoot'], self.target)
        self.assertEqual(self.m.root, self.target)
        order = [c for c in self.m.calls if c.startswith('systemctl')]
        self.assertEqual(order, ['systemctl stop docker.socket docker.service', 'systemctl daemon-reload',
                                 'systemctl start docker.service'])

    def test_when_docker_does_not_run_again_what_it_ran_everything_is_put_back(self):
        self.m.after_start = ['container prf-proxy']              # the swarm service does not come back
        self.assertEqual(self.call('move', '--expect', self.planned()), 1)
        self.assertIn('service isle_backend', '\n'.join(self.io.lines))
        self.assertFalse(self.m.daemon.exists()); self.assertFalse(self.m.drop_in.exists())   # as it was: none of them
        self.assertTrue(Path(self.m.default, 'overlay2/abc/layer').exists())                  # the old folder untouched
        self.assertEqual(self.m.root, self.m.default)                                          # Docker on it again
        self.assertFalse(self.m.state.exists())

    def test_a_changed_machine_or_a_wrong_id_stops_before_docker_does(self):
        ident = self.planned()
        self.m.running = self.m.running + ['container new-one']
        self.assertEqual(self.call('move', '--expect', ident), 1)
        self.assertIn('not as that plan read it', self.io.lines[-1])
        self.assertEqual(self.call('move', '--expect', 'not-an-id'), 1)
        self.assertFalse(any(c.startswith('systemctl') for c in self.m.calls))
        self.m.root_user = False
        self.assertEqual(self.call('move', '--expect', self.planned()), 1); self.assertIn('sudo', self.io.lines[-1])

    def test_too_little_room_stops_before_docker_does(self):
        self.m.free_bytes = 1
        self.assertEqual(self.call('move', '--expect', self.planned()), 1)
        self.assertIn('bytes free', self.io.lines[-1])
        self.assertFalse(any(c.startswith('systemctl') for c in self.m.calls))

    def test_refusals(self):
        for rows, why in (([], 'no partition'), ([partition(self.mount), partition(self.mount)], 'more than one'),
                          ([partition(self.mount, filesystem='vfat')], 'ext4 or xfs'),
                          ([partition(self.mount, deviceClass='flash')], 'must be on a fixed device'),
                          ([partition(self.mount, deviceClass='dock')], 'this device is dock'),
                          ([partition(self.mount, mountedReadOnly=True)], 'writable'),
                          ([partition(self.mount, roleState='marker differs')], 'marker differs')):
            self.m.partitions = rows
            self.assertEqual(self.call('plan'), 1, why); self.assertIn(why, self.io.lines[-1])

    def test_finish_removes_the_old_folder_only_with_its_own_plan(self):
        self.assertEqual(self.call('move', '--expect', self.planned()), 0)
        self.assertEqual(self.call('finish'), 0)
        ident = self.io.lines[-1].split()[-1]
        self.assertTrue(Path(self.m.default + dr.MOVED).exists())
        self.assertEqual(self.call('finish', '--expect', '0' * 64), 1)
        self.assertEqual(self.call('finish', '--expect', ident), 0)
        self.assertFalse(Path(self.m.default + dr.MOVED).exists())
        self.assertEqual(self.call('finish'), 1); self.assertIn('no old folder', self.io.lines[-1])

    def test_a_container_nothing_starts_again_stops_the_plan(self):
        self.m.policies['prf-proxy'] = ('no', 'isle-registry')            # restart "no", like the isle's apps
        self.assertEqual(self.call('plan'), 1); self.assertIn('nothing would start prf-proxy again', self.io.lines[-1])
        self.assertIn('slot gate', self.io.lines[-1])
        unit = self.m.units / 'isle-app-registry.service'
        compose = 'ExecStart=/usr/bin/docker compose -p isle-registry -f a.yml up -d\n'
        unit.write_text('[Unit]\n[Service]\n' + compose + '[Install]\nWantedBy=mnt-a.mount\n')
        self.assertEqual(self.call('plan'), 1)                                 # a unit that Docker does not start
        unit.write_text('[Unit]\n[Service]\n' + compose + '[Install]\nWantedBy=mnt-a.mount docker.service\n')
        self.planned()                                                         # the unit follows Docker
        self.m.policies['prf-proxy'] = ('no', 'isle-other')
        self.assertEqual(self.call('plan'), 1)                                 # a unit for another project only

    def test_status_and_the_role(self):
        self.assertEqual(self.call('status'), 0)
        self.assertEqual(json.loads('\n'.join(self.io.lines))['dataRoot'], self.m.default)
        self.assertIn('container-data', sr.ROLES)


if __name__ == '__main__':
    unittest.main()
