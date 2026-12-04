#!/usr/bin/env python3
"""storage_profile.py: the link of each drive, measuring by reads only, the survey of drives, partitions and Docker
volumes, the device-report facts and the isle view.

A made-up machine: the kernel's files (sysfs) are a dictionary, the block device and mount reports are made up, and
the "raw drive" that is measured is a temporary file on disk, read with O_DIRECT as a drive would be.  No real drive,
record, Docker or network is touched.
"""
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import storage_profile as sp  # noqa: E402

S = '/sys/devices/pci0000:00'
SYSFS = {
    # two SATA disks
    '/sys/block/sda/device': S + '/0000:00:1f.2/ata1/host0/target0:0:0/0:0:0:0',
    '/sys/block/sdb/device': S + '/0000:00:1f.2/ata2/host1/target1:0:0/1:0:0:0',
    '/sys/class/ata_link/link1/sata_spd': '6.0 Gbps', '/sys/class/ata_link/link2/sata_spd': '3.0 Gbps',
    # two drives in one USB dock: one connection, two LUNs
    '/sys/block/sdc/device': S + '/0000:00:14.0/usb4/4-1/4-1:1.0/host6/target6:0:0/6:0:0:0',
    '/sys/block/sdd/device': S + '/0000:00:14.0/usb4/4-1/4-1:1.0/host6/target6:0:0/6:0:0:1',
    S + '/0000:00:14.0/usb4/4-1/speed': '5000', S + '/0000:00:14.0/usb4/4-1/product': 'Dual Bay Dock',
    S + '/0000:00:14.0/usb4/4-1/4-1:1.0/driver': '/sys/bus/usb/drivers/uas',
    # an NVMe drive on one PCIe lane
    '/sys/block/nvme0n1/device': S + '/0000:00:1c.0/0000:02:00.0/nvme/nvme0',
    S + '/0000:00:1c.0/0000:02:00.0/current_link_speed': '8.0 GT/s PCIe', S + '/0000:00:1c.0/0000:02:00.0/current_link_width': '1',
    S + '/0000:00:1c.0/0000:02:00.0/max_link_speed': '8.0 GT/s PCIe', S + '/0000:00:1c.0/0000:02:00.0/max_link_width': '4',
    # a USB 2 stick with the older driver
    '/sys/block/sde/device': S + '/0000:00:14.0/usb1/1-2/1-2:1.0/host9/target9:0:0/9:0:0:0',
    S + '/0000:00:14.0/usb1/1-2/speed': '480', S + '/0000:00:14.0/usb1/1-2/1-2:1.0/driver': '/sys/bus/usb/drivers/usb-storage',
}
NET = {'eno1': dict(operstate='up', speed='1000', device=True), 'wlx0a1b2c3d4e5f': dict(operstate='up', device=True, wireless=True),
       'docker0': dict(operstate='up'), 'enp3s0': dict(operstate='down', device=True)}
VOLUMES = [dict(Name='polari-isle_backend-data', Labels='com.docker.compose.project=polari-isle', Links='1', Size='30.5MB',
                Mountpoint='/data/docker/volumes/polari-isle_backend-data/_data'),
           dict(Name='forge_git', Labels='com.docker.stack.namespace=polari-forge', Links='1', Size='1.2GB',
                Mountpoint='/dock/volumes/forge_git/_data'),
           dict(Name='a' * 64, Labels='com.docker.volume.anonymous=', Links='0', Size='4kB', Mountpoint='/data/docker/volumes/x/_data')]


class Machine(sp.Io):
    def __init__(self, tmp, root=True):
        self.tmp = Path(tmp)
        self.records = self.tmp / 'device-records.json'
        self.profiles = self.tmp / 'drive-profiles.json'
        self.root_user, self.said, self.stats, self.raw = root, [], {}, {}
        self.disks = [
            dict(name='sda', type='disk', size=128 * 10**9, serial='SYS1', model='System SSD', rota=False, tran='sata', children=[
                dict(name='sda2', type='part', size=127 * 10**9, fstype='ext4', uuid='root-0001', mountpoints=['/'])]),
            dict(name='sdb', type='disk', size=500 * 10**9, serial='HDD1', model='Archive HDD', rota=True, tran='sata', children=[
                dict(name='sdb1', type='part', size=499 * 10**9, fstype='ext4', uuid='data-0001', mountpoints=['/data'])]),
            dict(name='sdc', type='disk', size=2 * 10**12, serial='DOCK1', model='Dock HDD', rota=True, tran='usb', hotplug=True, children=[
                dict(name='sdc1', type='part', size=2 * 10**12, fstype='ext4', uuid='dock-0001', mountpoints=['/dock'])]),
            dict(name='sdd', type='disk', size=250 * 10**9, serial='DOCK2', model='Dock SSD', rota=False, tran='usb', hotplug=True)]

    def tree(self): return dict(blockdevices=self.disks)
    def datasets(self): return []
    def usage(self, path): return 0, {'/': 17 * 10**9, '/data': 418 * 10**9, '/dock': 1945 * 10**9}[path]
    def is_root(self): return self.root_user
    def now(self): return '2026-12-04T22:00:00+00:00'
    def say(self, line=''): self.said.append(line)
    def machine(self): return 'test-machine'
    def mounts(self):
        return [dict(target=t, fsroot='/', uuid=u, options='rw') for t, u in (('/', 'root-0001'), ('/data', 'data-0001'), ('/dock', 'dock-0001'))]

    def read(self, path):
        if path.startswith('/sys/class/net/'):
            _, name, leaf = path.rsplit('/', 2)
            return NET.get(name, {}).get(leaf)
        value = SYSFS.get(path)
        return None if value is None or value.startswith('/sys/') else value

    def real(self, path):
        value = SYSFS.get(path)
        return value if value and value.startswith('/sys/') else path

    def exists(self, path):
        _, name, leaf = path.rsplit('/', 2)
        return bool(NET.get(name, {}).get(leaf))

    def run(self, argv, **kw):
        if argv[:3] == ['docker', 'system', 'df']: return subprocess.CompletedProcess(argv, 0, json.dumps(VOLUMES), '')
        if argv[:2] == ['getent', 'ahostsv4']: return subprocess.CompletedProcess(argv, 0, '192.0.2.10 STREAM api.polari.isle\n', '')
        if argv[:3] == ['ip', '-j', 'route']: return subprocess.CompletedProcess(argv, 0, '[{"dst":"192.0.2.10","dev":"eno1"}]', '')
        if argv[:2] == ['iw', 'dev']: return subprocess.CompletedProcess(argv, 0, '\ttx bitrate: 72.2 MBit/s\n', '')
        raise AssertionError('unexpected command %r' % argv)

    # the raw drive: a file on disk, read with O_DIRECT
    def open_raw(self, name): return os.open(self.raw[name], os.O_RDONLY | os.O_DIRECT)
    def disk_stat(self, name): return self.stats.get(name, (0, 0))


def listdir_net(path):
    return sorted(NET) if path == '/sys/class/net' else os.listdir(path)


class Profile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.m = Machine(self.tmp.name)
        self.listdir, sp.os.listdir = sp.os.listdir, listdir_net

    def tearDown(self):
        sp.os.listdir = self.listdir
        self.tmp.cleanup()

    def test_links_and_ceilings(self):
        got = {name: sp.link(self.m, name) for name in ('sda', 'sdb', 'sdc', 'sdd', 'nvme0n1', 'sde')}
        self.assertEqual((got['sda']['bus'], got['sda']['ceilingMBps'], got['sda']['sharedLink']), ('sata', 600, None))
        self.assertEqual(got['sdb']['ceilingMBps'], 300)
        self.assertEqual((got['sdc']['bus'], got['sdc']['ceilingMBps'], got['sdc']['sharedLink']), ('usb', 450, 'usb4/4-1'))
        self.assertEqual(got['sdd']['sharedLink'], 'usb4/4-1')                     # the other bay: the same connection
        self.assertEqual(got['sdc']['bridge'], 'Dual Bay Dock')
        self.assertEqual((got['nvme0n1']['bus'], got['nvme0n1']['ceilingMBps']), ('pcie', 985))
        self.assertIn('x1', got['nvme0n1']['rate']); self.assertIn('x4', got['nvme0n1']['rate'])
        self.assertEqual((got['sde']['ceilingMBps'], got['sde']['rate']), (40, 'USB 480 Mb/s, usb-storage'))
        self.assertEqual(sp.usb_ceiling(5000, 'usb-storage'), 400)
        self.assertEqual(sp.usb_ceiling(10000, 'uas'), 900)

    def test_survey_drives_partitions_volumes_links(self):
        doc = sp.local_survey(self.m)
        by = {d['name']: d for d in doc['drives']}
        self.assertEqual(by['sdc']['id'], sp.drive_id('DOCK1'))
        self.assertNotIn('DOCK1', json.dumps(doc))                                 # the serial is never reported
        self.assertEqual(by['sdb']['freeBytes'], 418 * 10**9)
        self.assertEqual([p['filesystemUuid'] for p in by['sdb']['partitions']], ['data-0001'])
        self.assertEqual(doc['sharedLinks'], [dict(id='usb4/4-1', drives=[by['sdc']['id'], by['sdd']['id']], ceilingMBps=450)])
        vols = {v['name']: v for v in doc['volumes']}
        self.assertEqual(vols['polari-isle_backend-data'], dict(name='polari-isle_backend-data', anonymous=False, app='polari-isle',
                         sizeBytes=30500000, inUse=True, filesystemUuid='data-0001'))
        self.assertEqual((vols['forge_git']['app'], vols['forge_git']['filesystemUuid']), ('polari-forge', 'dock-0001'))
        self.assertEqual(doc['anonymousVolumes'], dict(count=1, sizeBytes=4000))
        self.assertEqual(doc['totals'], dict(sizeBytes=2878 * 10**9, freeBytes=2380 * 10**9, volumeBytes=1230504000))
        links = sp.network_links(self.m)
        self.assertEqual(links, [dict(name='eno1', kind='wired', speedMbps=1000, ceilingMBps=115, carriesIsle=True),
                                 dict(name='wlx-adapter-1', kind='wifi', speedMbps=72, ceilingMBps=5, carriesIsle=False)])
        self.assertNotIn('0a1b2c3d4e5f', json.dumps(links))                        # a hardware address in a name is not reported

    def make_raw(self, name, mib):
        path = Path(self.tmp.name) / (name + '.raw')
        with open(path, 'wb') as f:
            for _ in range(mib): f.write(os.urandom(1 << 20))
        self.m.raw[name] = str(path)
        return mib << 20

    def test_measure_reads_only_and_keeps_the_result(self):
        size = self.make_raw('sdb', 48)
        before = Path(self.m.raw['sdb']).read_bytes()
        drive = dict(name='sdb', id='drive-x', sizeBytes=size, link=dict(ceilingMBps=600))
        got = sp.measure(self.m, drive, 3, random.Random(1))
        self.assertEqual(len(got['sequentialMBps']), 3)
        self.assertTrue(all(r > 0 for r in got['sequentialMBps']), got)
        self.assertGreater(got['randomReadsPerSecond'], 0)
        self.assertIsNotNone(got['randomMedianMs'])
        self.assertFalse(got['disturbed'])
        self.assertEqual(Path(self.m.raw['sdb']).read_bytes(), before)              # nothing written

    def test_other_io_marks_the_result_disturbed(self):
        size = self.make_raw('sdb', 8)
        counts = iter([(0, 0), (0, 10**7)])                                         # about 5 GB written by someone else
        self.m.disk_stat = lambda name: next(counts)
        got = sp.measure(self.m, dict(name='sdb', sizeBytes=size, link=dict(ceilingMBps=None)), 3)
        self.assertTrue(got['disturbed']); self.assertEqual(got['otherIoBytes'], 512 * 10**7)
        self.assertEqual(got['limitedBy'], 'drive')

    def test_measure_verb_needs_root_and_keeps_profiles(self):
        user = Machine(self.tmp.name, root=False)
        self.assertEqual(sp.main(['drive', 'measure', 'sdb'], io=user), 1)
        self.assertIn('sudo', user.said[-1])
        self.assertFalse(self.m.profiles.exists())
        self.make_raw('sdc', 8); self.make_raw('sdd', 8)
        for d in self.m.disks: d['size'] = 8 << 20                                  # the made-up drives are the 8 MiB files
        self.m.raw.update(sda=self.m.raw['sdc'], sdb=self.m.raw['sdc'])
        self.assertEqual(sp.main(['drive', 'measure', '--all', '--seconds', '3', '--table'], io=self.m), 0, '\n'.join(self.m.said))
        kept = json.loads(self.m.profiles.read_text())
        self.assertEqual(set(kept['drives']), {sp.drive_id(s) for s in ('SYS1', 'HDD1', 'DOCK1', 'DOCK2')})
        self.assertIn('togetherMBps', kept['sharedLinks']['usb4/4-1'])
        self.assertEqual(sp.main(['drive', 'measure', 'sdz'], io=self.m), 1)
        self.assertEqual(sp.main(['drive', 'measure', 'sdb', '--seconds', '1'], io=self.m), 1)
        doc = sp.local_survey(self.m)                                               # the survey now carries the speeds
        self.assertTrue(all('measured' in d for d in doc['drives']))
        self.assertIn('measured', doc['sharedLinks'][0])

    def test_facts_round_trip_into_the_isle_view(self):
        drives_fact, links_fact = sp.report_facts(self.m)
        fact = lambda value: dict(status='observed', observed_at='2026-12-04T22:00:00+00:00', source='test', value=value)
        doc = sp.read_drives_fact(fact(drives_fact))
        self.assertEqual(len(doc['drives']), 4)
        self.assertEqual(sp.read_links_fact(fact(links_fact))[0]['name'], 'eno1')
        self.assertIsNone(sp.read_drives_fact(fact('{"schemaVersion":2}')))
        self.assertIsNone(sp.read_drives_fact(fact('not json')))
        import storage_isle
        listing = [dict(name='alpha', capability_evidence=dict(facts={sp.DRIVES_FACT: fact(drives_fact), sp.LINKS_FACT: fact(links_fact)})),
                   dict(name='beta', capability_evidence=dict(facts={})),
                   dict(name='gamma', capability_evidence=dict(facts={sp.DRIVES_FACT: fact('{broken')}))]
        real, storage_isle.device_list = storage_isle.device_list, lambda io: listing
        try:
            self.assertEqual(sp.main(['survey', '--isle'], io=self.m), 0)
            answer = json.loads(self.m.said[-1])
            self.assertEqual([d['state'] for d in answer['result']['devices']], ['reported', 'no drive report', 'drive report not readable'])
            self.assertEqual(answer['result']['totals']['sizeBytes'], 2878 * 10**9)
            self.m.said = []
            self.assertEqual(sp.main(['survey', '--isle', '--table'], io=self.m), 0)
            text = '\n'.join(self.m.said)
            self.assertIn('Shared link usb4/4-1', text); self.assertIn('Isle: 2.878 TB on 1 machines', text)
            self.assertIn('beta: no drive report', text)
        finally:
            storage_isle.device_list = real

    def test_usage(self):
        self.assertEqual(sp.main(['drive'], io=self.m), 2)
        self.assertEqual(sp.main(['survey', '--everything'], io=self.m), 2)


if __name__ == '__main__':
    unittest.main()
