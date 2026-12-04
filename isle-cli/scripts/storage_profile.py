#!/usr/bin/env python3
"""isle storage drive list | drive measure | survey [--isle]: how fast each drive of a machine can stream data, through
what it is connected by, and what is kept where.

A drive's speed has two limits: the drive itself and the link that connects it to the machine (SATA, USB, PCIe).  The
link is read from the kernel (sysfs) and gives a ceiling in MB/s that no measurement can pass.  Drives behind one USB
connection (two bays of one dock) share that ceiling: `sharedLink` names the connection, the same name for each.

`sudo isle storage drive measure` reads the raw drive, never writes, and keeps the result in drive-profiles.json beside
the storage records.  Sequential reads of 1 MiB at three places (start, middle, end: a spinning disk is slower toward
its end), random reads of 4 KiB one at a time.  The cache of the machine is bypassed (O_DIRECT).  Other reads and
writes on the drive during the run are counted from the kernel's own counters and reported: such a result is lower
than the drive can do.  Drives that share a link are then measured together, which is what the link really carries.

`survey` is every drive, every partition (roles or not), every Docker volume and the network links, with totals in TB.
Each machine adds the same to its device report (the facts isle.storage_drives and isle.network_links,
capabilities.py), so `survey --isle` prints the whole isle from the core's device list.  A drive is named in a report
by an opaque identifier made from its serial; the serial itself is never reported.  Mount folders are not reported.
"""
from datetime import datetime, timezone
import hashlib
import json
import mmap
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import threading
import time

import storage_devices
import storage_roles as sr

PROFILES = Path('/etc/isle-mesh/storage/drive-profiles.json')
DRIVES_FACT, LINKS_FACT = 'isle.storage_drives', 'isle.network_links'
MAX_DRIVES, MAX_PARTITIONS, MAX_VOLUMES, MAX_LINKS = 32, 32, 128, 16
SEQ_CHUNK, RANDOM_CHUNK = 1 << 20, 4096
REGIONS = (0.05, 0.5, 0.9)
BUSY_SHARE = 0.05                    # other I/O above this share of ours marks a measurement as disturbed
MB = 1000 * 1000
SATA_MBPS = {'1.5': 150, '3.0': 300, '6.0': 600}                     # after 8b/10b coding
PCIE_LANE_MBPS = {'2.5': 250, '5.0': 500, '8.0': 985, '16.0': 1969, '32.0': 3938, '64.0': 7563}
HARDWARE_NAME = re.compile(r'(wlx|enx)[0-9a-fA-F]{12}\Z')
VIRTUAL_NETS = re.compile(r'(lo|docker|br-|veth|virbr|vnet|macvtap|tap|tun|wg|isle-|vxlan|cali|flannel)')
USAGE = ('Usage: isle storage drive list [--table]\n'
         '       sudo isle storage drive measure <drive>|--all [--seconds N] [--table]   (reads only; N = 3..120, default 9)\n'
         '       isle storage survey [--isle] [--table]')


def usb_ceiling(speed_mbps, driver):
    """MB/s a USB link carries in practice for storage: UAS, or the older bulk-only usb-storage."""
    if speed_mbps >= 20000: return 1800
    if speed_mbps >= 10000: return 900 if driver == 'uas' else 700
    if speed_mbps >= 5000: return 450 if driver == 'uas' else 400
    if speed_mbps >= 480: return 40
    return max(1, speed_mbps // 10)


class Io(sr.Io):
    """sysfs, the raw drives and the clock; a test replaces it."""
    sys_root = '/sys'
    profiles = PROFILES

    def read(self, path):
        try: return Path(path).read_text().strip()
        except OSError: return None

    def real(self, path):
        try: return os.path.realpath(path)
        except OSError: return None

    def exists(self, path): return os.path.exists(path)
    def clock(self): return time.monotonic()

    def open_raw(self, name): return os.open('/dev/' + name, os.O_RDONLY | os.O_DIRECT)
    def read_at(self, fd, buf, offset): return os.preadv(fd, [buf], offset)
    def close(self, fd): os.close(fd)

    def disk_stat(self, name):
        """(sectors read, sectors written) from the kernel's counters for the whole drive."""
        fields = (self.read('%s/block/%s/stat' % (self.sys_root, name)) or '').split()
        return (int(fields[2]), int(fields[6])) if len(fields) >= 7 else (0, 0)


# ---- the link of a drive ---------------------------------------------------------------------------------------

def _ancestors(path):
    while path and path not in ('/', '.'):
        yield path
        path = os.path.dirname(path)


def link(io, name):
    """What connects drive `name` to the machine: {bus, rate, ceilingMBps, sharedLink}."""
    device = io.real('%s/block/%s/device' % (io.sys_root, name)) or ''
    parts = device.split('/')
    usb = next((i for i, p in enumerate(parts) if re.fullmatch(r'usb\d+', p)), None)
    if usb is not None and usb + 1 < len(parts):
        top = '/'.join(parts[:usb + 2])                          # the device plugged into the machine's port
        near = next((a for a in _ancestors(device) if io.read(a + '/speed') and len(a) >= len(top)), top)
        speeds = [int(float(io.read(a + '/speed') or 0)) for a in (top, near)]
        speed = min(s for s in speeds if s) if any(speeds) else 0
        iface = next((p for p in parts[usb + 1:] if ':' in p), None)
        driver = os.path.basename(io.real('/'.join(parts[:parts.index(iface) + 1]) + '/driver') or '') if iface else ''
        product = ' '.join(filter(None, (io.read(near + '/manufacturer'), io.read(near + '/product'))))
        return dict(bus='usb', rate='USB %s Mb/s, %s' % (speed, driver or 'driver not known'), ceilingMBps=usb_ceiling(speed, driver),
                    sharedLink='%s/%s' % (parts[usb], parts[usb + 1]), bridge=product or None)
    ata = next((p for p in parts if re.fullmatch(r'ata\d+', p)), None)
    if ata:
        rate = io.read('%s/class/ata_link/link%s/sata_spd' % (io.sys_root, ata[3:])) or ''
        number = rate.split(' ')[0]
        return dict(bus='sata', rate='SATA ' + (rate or 'speed not known'), ceilingMBps=SATA_MBPS.get(number), sharedLink=None, bridge=None)
    for a in _ancestors(device):
        speed = io.read(a + '/current_link_speed')
        if speed:
            width = io.read(a + '/current_link_width') or '0'
            top_speed, top_width = io.read(a + '/max_link_speed') or '?', io.read(a + '/max_link_width') or '?'
            lane = PCIE_LANE_MBPS.get(speed.split(' ')[0])
            ceiling = lane * int(width) if lane and width.isdigit() else None
            return dict(bus='pcie', rate='PCIe %s x%s (the slot and drive can do %s x%s)' % (speed.split(' PCIe')[0], width,
                        top_speed.split(' PCIe')[0], top_width), ceilingMBps=ceiling, sharedLink=None, bridge=None)
    if '/virtio' in device: return dict(bus='virtio', rate='virtual disk', ceilingMBps=None, sharedLink=None, bridge=None)
    if '/mmc' in device: return dict(bus='mmc', rate='memory card', ceilingMBps=None, sharedLink=None, bridge=None)
    return dict(bus='unknown', rate='not known', ceilingMBps=None, sharedLink=None, bridge=None)


def drive_id(serial):
    return 'drive-' + hashlib.sha256(serial.encode()).hexdigest()[:12] if serial else None


# ---- measuring ---------------------------------------------------------------------------------------------------

def _sequential(io, name, size, at, seconds):
    """MB/s of 1 MiB reads, one after another, from the place `at` (0..1) of the drive."""
    fd, buf = io.open_raw(name), mmap.mmap(-1, SEQ_CHUNK)
    try:
        offset = int(size * at) // SEQ_CHUNK * SEQ_CHUNK
        start, done = io.clock(), 0
        while io.clock() - start < seconds and offset + SEQ_CHUNK <= size:
            got = io.read_at(fd, buf, offset)
            if got <= 0: break
            done += got; offset += got
        spent = max(io.clock() - start, 1e-6)
        return done, done / spent / MB
    finally:
        io.close(fd); buf.close()


def _random(io, name, size, seconds, rng):
    """(bytes, reads per second, median milliseconds) of 4 KiB reads at random places, one at a time."""
    fd, buf = io.open_raw(name), mmap.mmap(-1, RANDOM_CHUNK)
    try:
        blocks, waits = size // RANDOM_CHUNK, []
        start = io.clock()
        while io.clock() - start < seconds and blocks:
            began = io.clock()
            io.read_at(fd, buf, rng.randrange(blocks) * RANDOM_CHUNK)
            waits.append(io.clock() - began)
        spent = max(io.clock() - start, 1e-6)
        waits.sort()
        return len(waits) * RANDOM_CHUNK, len(waits) / spent, (waits[len(waits) // 2] * 1000 if waits else None)
    finally:
        io.close(fd); buf.close()


def measure(io, drive, seconds, rng=None):
    """One drive, read only.  `drive` is a row of drives()."""
    name, size = drive['name'], drive['sizeBytes']
    before = io.disk_stat(name)
    ours, regions = 0, []
    for at in REGIONS:
        done, rate = _sequential(io, name, size, at, seconds * 2 / 3 / len(REGIONS))
        ours += done; regions.append(round(rate, 1))
    done, iops, latency = _random(io, name, size, seconds / 3, rng or random.Random())
    ours += done
    after = io.disk_stat(name)
    other_read = max(0, (after[0] - before[0]) * 512 - ours)
    other_written = max(0, (after[1] - before[1]) * 512)
    best = max(regions)
    ceiling = drive['link']['ceilingMBps']
    result = dict(measuredAt=io.now(), seconds=seconds, sequentialMBps=regions, bestSequentialMBps=best,
                  randomReadsPerSecond=round(iops, 1), randomMedianMs=round(latency, 3) if latency is not None else None,
                  otherIoBytes=other_read + other_written, disturbed=(other_read + other_written) > BUSY_SHARE * ours,
                  limitedBy='link' if ceiling and best >= 0.85 * ceiling else 'drive')
    return result


def measure_together(io, drives, seconds):
    """Drives that share one link, read at once from their middles: what the link carries in total (MB/s)."""
    rates = {}

    def one(d): rates[d['name']] = _sequential(io, d['name'], d['sizeBytes'], 0.5, seconds)[1]
    threads = [threading.Thread(target=one, args=(d,)) for d in drives]
    for t in threads: t.start()
    for t in threads: t.join()
    return dict(measuredAt=io.now(), seconds=seconds, eachMBps={d['id']: round(rates.get(d['name'], 0), 1) for d in drives},
                togetherMBps=round(sum(rates.values()), 1))


def read_profiles(io):
    try: doc = json.loads(Path(io.profiles).read_text())
    except (OSError, ValueError): return dict(schemaVersion=1, drives={}, sharedLinks={})
    if not isinstance(doc, dict) or doc.get('schemaVersion') != 1: return dict(schemaVersion=1, drives={}, sharedLinks={})
    for key in ('drives', 'sharedLinks'):
        if not isinstance(doc.get(key), dict): doc[key] = {}
    return doc


def write_profiles(io, doc):
    path = Path(io.profiles)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.new')
    temp.write_text(json.dumps(doc, indent=2, sort_keys=True) + '\n')
    os.chmod(temp, 0o644)
    os.replace(temp, path)


# ---- what the machine has ----------------------------------------------------------------------------------------

def drives(io, profiles=None):
    profiles = profiles or read_profiles(io)
    _, found, partitions = sr.survey(io)
    rows = []
    for d in found:
        ident = drive_id(d['serial'])
        parts = [p for p in partitions if p.get('device') == d['name']]
        row = dict(name=d['name'], id=ident, model=d['model'], medium=d['medium'], sizeBytes=d['sizeBytes'], system=d['system'],
                   hotplug=d['hotplug'], deviceClass=d.get('class'), link=link(io, d['name']),
                   freeBytes=sum(p.get('availableBytes', 0) for p in parts),
                   partitions=[dict(name=p['name'], filesystemUuid=p['filesystemUuid'], filesystem=p['filesystem'],
                                    sizeBytes=p['sizeBytes'], mounted=bool(p['mount']), system=p['system'], roles=list(p['roles']),
                                    roleState=p['roleState'], datasets=p['datasets'],
                                    **({'availableBytes': p['availableBytes']} if 'availableBytes' in p else {}))
                               for p in parts][:MAX_PARTITIONS])
        if ident and ident in profiles['drives']: row['measured'] = profiles['drives'][ident]
        rows.append(row)
    return rows[:MAX_DRIVES], [p for p in partitions if p.get('device') is None]


def shared_links(rows, profiles):
    groups = {}
    for d in rows:
        if d['link']['sharedLink']: groups.setdefault(d['link']['sharedLink'], []).append(d)
    out = []
    for key, members in sorted(groups.items()):
        if len(members) < 2: continue
        entry = dict(id=key, drives=[d['id'] or d['name'] for d in members], ceilingMBps=members[0]['link']['ceilingMBps'])
        if key in profiles['sharedLinks']: entry['measured'] = profiles['sharedLinks'][key]
        out.append(entry)
    return out


_UNITS = {'B': 1, 'kB': 1e3, 'KB': 1e3, 'MB': 1e6, 'GB': 1e9, 'TB': 1e12}


def _bytes(text):
    m = re.fullmatch(r'([0-9.]+)\s*([kKMGT]?B)', str(text or '').strip())
    return int(float(m.group(1)) * _UNITS[m.group(2)]) if m else None


def volumes(io):
    """Docker's volumes with their size, the app that labels them and the partition that holds them.  [] without Docker."""
    try:
        done = io.run(['docker', 'system', 'df', '-v', '--format', '{{json .Volumes}}'], capture_output=True, text=True, timeout=120)
        listed = json.loads(done.stdout) if done.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    try: mounts = io.mounts()
    except (OSError, ValueError, subprocess.SubprocessError): mounts = []
    where = sorted(((m.get('target') or '', m.get('uuid')) for m in mounts if m.get('uuid') and (m.get('fsroot') or '/') == '/'),
                   key=lambda m: -len(m[0]))
    rows = []
    for v in listed if isinstance(listed, list) else []:
        if not isinstance(v, dict) or not isinstance(v.get('Name'), str): continue
        labels = dict(item.split('=', 1) for item in str(v.get('Labels') or '').split(',') if '=' in item)
        point = str(v.get('Mountpoint') or '')
        uuid = next((u for target, u in where if point == target or point.startswith(target.rstrip('/') + '/')), None)
        rows.append(dict(name=v['Name'], anonymous='com.docker.volume.anonymous' in str(v.get('Labels') or ''),
                         app=labels.get('com.docker.stack.namespace') or labels.get('com.docker.compose.project'),
                         sizeBytes=_bytes(v.get('Size')), inUse=str(v.get('Links') or '0') not in ('0', 'N/A'),
                         filesystemUuid=uuid))
    return rows


def network_links(io):
    """The machine's network interfaces that are up: wired or Wi-Fi, their rate, and whether isle traffic uses them."""
    carrier = None
    try:
        host = io.run(['getent', 'ahostsv4', 'api.polari.isle'], capture_output=True, text=True, timeout=5).stdout.split()
        route = io.run(['ip', '-j', 'route', 'get', host[0] if host else '192.0.2.1'], capture_output=True, text=True, timeout=5)
        carrier = (json.loads(route.stdout or '[]') or [{}])[0].get('dev')
    except (OSError, ValueError, IndexError, subprocess.SubprocessError, AttributeError):
        pass
    root = '%s/class/net' % io.sys_root
    try: names = sorted(os.listdir(root))
    except OSError: names = []
    rows = []
    for name in names:
        if VIRTUAL_NETS.match(name) or io.read('%s/%s/operstate' % (root, name)) != 'up': continue
        if not io.exists('%s/%s/device' % (root, name)): continue                    # no hardware under it
        wifi = io.exists('%s/%s/wireless' % (root, name))
        speed = None
        if wifi:
            try:
                said = io.run(['iw', 'dev', name, 'link'], capture_output=True, text=True, timeout=5).stdout
                m = re.search(r'tx bitrate:\s*([0-9.]+)\s*MBit/s', said)
                speed = int(float(m.group(1))) if m else None
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            text = io.read('%s/%s/speed' % (root, name))
            speed = int(text) if text and text.lstrip('-').isdigit() and int(text) > 0 else None
        shown = name
        if HARDWARE_NAME.match(name):                    # wlx/enx names carry the adapter's hardware address
            shown = '%s-adapter-%d' % (name[:3], sum(1 for r in rows if r['name'].startswith(name[:3])) + 1)
        rows.append(dict(name=shown, kind='wifi' if wifi else 'wired', speedMbps=speed,
                         ceilingMBps=int(speed * 0.92 / 8) if speed and not wifi else (int(speed * 0.6 / 8) if speed else None),
                         carriesIsle=name == carrier))
    return rows[:MAX_LINKS]


def local_survey(io):
    profiles = read_profiles(io)
    rows, away = drives(io, profiles)
    vols = volumes(io)
    named = [v for v in vols if not v['anonymous']]
    loose = [v for v in vols if v['anonymous']]
    return dict(schemaVersion=1, drives=rows, sharedLinks=shared_links(rows, profiles),
                awayPartitions=[dict(filesystemUuid=p['filesystemUuid'], roles=list(p['roles']), deviceClass=p.get('deviceClass')) for p in away],
                volumes=named[:MAX_VOLUMES], anonymousVolumes=dict(count=len(loose), sizeBytes=sum(v['sizeBytes'] or 0 for v in loose)),
                leftOutVolumes=max(0, len(named) - MAX_VOLUMES),
                totals=dict(sizeBytes=sum(d['sizeBytes'] for d in rows), freeBytes=sum(d['freeBytes'] for d in rows),
                            volumeBytes=sum(v['sizeBytes'] or 0 for v in vols)))


def report_facts(io=None):
    """For the device report: (isle.storage_drives, isle.network_links) as JSON strings; None for one that cannot be
    read.  Serials and mount folders are left out (drive rows carry the opaque id).  Never raises."""
    io = io or Io()
    try:
        doc = local_survey(io)
        drives_fact = json.dumps(doc, separators=(',', ':'), sort_keys=True)
    except Exception:
        drives_fact = None
    try:
        links_fact = json.dumps(dict(schemaVersion=1, links=network_links(io)), separators=(',', ':'), sort_keys=True)
    except Exception:
        links_fact = None
    return drives_fact, links_fact


# ---- printing ----------------------------------------------------------------------------------------------------

def tb(count):
    """TB with three places; below 10 GB in GB, so a small volume does not read as nothing."""
    if count is None: return '-'
    return '%.3f TB' % (count / 1e12) if count >= 1e10 or count == 0 else '%.2f GB' % (count / 1e9)


def _speed(d):
    m = d.get('measured')
    if not m: return 'not measured', '-'
    seq = '%s MB/s' % '/'.join('%g' % r for r in m['sequentialMBps']) + (' (disturbed)' if m.get('disturbed') else '')
    return seq + ', limited by the ' + m['limitedBy'], '%g/s' % m['randomReadsPerSecond']


def print_machine(io, name, doc, links=None):
    io.say('== %s' % name)
    io.say(sr._table(('DRIVE', 'MODEL', 'MEDIUM', 'LINK', 'CEILING', 'SEQUENTIAL (start/middle/end)', '4K READS', 'SIZE', 'FREE'),
           [(d.get('name') or d['id'] or '-', d['model'] or '-', d['medium'], d['link']['rate'],
             '%s MB/s' % d['link']['ceilingMBps'] if d['link']['ceilingMBps'] else '-') + _speed(d) + (tb(d['sizeBytes']), tb(d['freeBytes']))
            for d in doc['drives']]))
    for s in doc['sharedLinks']:
        m = s.get('measured')
        io.say('Shared link %s: %d drives on one connection, ceiling %s MB/s%s.' % (
            s['id'], len(s['drives']), s['ceilingMBps'] or '?', ', measured together %g MB/s' % m['togetherMBps'] if m else ', not measured together'))
    parts = [(d, p) for d in doc['drives'] for p in d['partitions']]
    if parts:
        io.say(sr._table(('DRIVE', 'PARTITION', 'FILESYSTEM', 'ROLES', 'SIZE', 'FREE', 'SYSTEM', 'VOLUMES'),
               [(d.get('name') or d['id'] or '-', p.get('name') or (p['filesystemUuid'] or '-')[:8], p['filesystem'] or '-',
                 ', '.join(p['roles']) or '-', tb(p['sizeBytes']), tb(p.get('availableBytes')) if 'availableBytes' in p else '-',
                 'yes' if p['system'] else 'no',
                 tb(sum(v['sizeBytes'] or 0 for v in doc['volumes'] if v['filesystemUuid'] and v['filesystemUuid'] == p['filesystemUuid']) or None))
                for d, p in parts]))
    if doc['volumes']:
        on = {p['filesystemUuid']: (d.get('name') or d['id'] or '-') + '/' + (p.get('name') or (p['filesystemUuid'] or '')[:8])
              for d, p in parts if p['filesystemUuid']}
        apps = {}
        for v in doc['volumes']: apps.setdefault((v['app'] or '(no app label)', on.get(v['filesystemUuid'], 'not known')), []).append(v)
        io.say(sr._table(('APP', 'ON', 'VOLUMES', 'SIZE'),
               [(app, where, len(vs), tb(sum(v['sizeBytes'] or 0 for v in vs))) for (app, where), vs in sorted(apps.items())]))
    if doc['anonymousVolumes']['count']:
        io.say('%d anonymous volumes hold %s.' % (doc['anonymousVolumes']['count'], tb(doc['anonymousVolumes']['sizeBytes'])))
    for l in (links or []):
        io.say('Network %s: %s, %s%s.' % (l['name'], l['kind'], '%s Mb/s (about %s MB/s)' % (l['speedMbps'], l['ceilingMBps'])
               if l['speedMbps'] else 'rate not known', ', carries isle traffic' if l['carriesIsle'] else ''))
    t = doc['totals']
    io.say('Total: %s on %d drives, %s free on mounted partitions, %s in Docker volumes.' % (
        tb(t['sizeBytes']), len(doc['drives']), tb(t['freeBytes']), tb(t['volumeBytes'])))


# ---- the whole isle ----------------------------------------------------------------------------------------------

def read_drives_fact(fact):
    try:
        if fact['status'] != 'observed': return None
        doc = json.loads(fact['value'])
        if doc.get('schemaVersion') != 1 or not isinstance(doc.get('drives'), list) or len(doc['drives']) > MAX_DRIVES: return None
        for d in doc['drives']:
            if not isinstance(d.get('link'), dict) or type(d.get('sizeBytes')) is not int or not isinstance(d.get('partitions'), list): return None
        if not isinstance(doc.get('volumes'), list) or not isinstance(doc.get('totals'), dict): return None
        doc['observedAt'] = fact['observed_at']
        return doc
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def read_links_fact(fact):
    try:
        if fact['status'] != 'observed': return None
        doc = json.loads(fact['value'])
        return doc['links'] if doc.get('schemaVersion') == 1 and isinstance(doc.get('links'), list) else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def isle(io, plain):
    import storage_isle
    listing = storage_isle.device_list(io)
    out = []
    for d in listing:
        name = d.get('name')
        if d.get('is_mock') or not isinstance(name, str) or not storage_isle.DEVICE.match(name): continue
        facts = (d.get('capability_evidence') or {}).get('facts') if isinstance(d.get('capability_evidence'), dict) else None
        facts = facts if isinstance(facts, dict) else {}
        doc = read_drives_fact(facts[DRIVES_FACT]) if DRIVES_FACT in facts else None
        links = read_links_fact(facts[LINKS_FACT]) if LINKS_FACT in facts else None
        out.append(dict(device=name, survey=doc, links=links,
                        state='reported' if doc else 'no drive report' if DRIVES_FACT not in facts else 'drive report not readable'))
    out.sort(key=lambda m: m['device'])
    told = [m for m in out if m['survey']]
    totals = {k: sum(m['survey']['totals'][k] for m in told) for k in ('sizeBytes', 'freeBytes', 'volumeBytes')}
    if not plain:
        io.say(json.dumps(dict(ok=True, evaluatedAt=io.now(), operation='storage.survey', readOnly=True, scope='isle',
                               result=dict(devices=out, totals=totals))))
        return 0
    for m in out:
        if m['survey']: print_machine(io, '%s (reported %s)' % (m['device'], m['survey']['observedAt']), m['survey'], m['links']); io.say()
        else: io.say('== %s: %s (its isle CLI may be older than this view).' % (m['device'], m['state']))
    io.say('Isle: %s on %d machines, %s free, %s in Docker volumes.' % (tb(totals['sizeBytes']), len(told), tb(totals['freeBytes']), tb(totals['volumeBytes'])))
    io.say('This is what each machine last reported, not a check. Speeds are measured on each machine: sudo isle storage drive measure --all')
    return 0


# ---- verbs -------------------------------------------------------------------------------------------------------

def _answer(io, operation, ok, **body):
    io.say(json.dumps(dict(ok=ok, evaluatedAt=io.now(), operation=operation, **body)))
    return 0 if ok else 1


def main(argv=None, io=None):
    io = io or Io()
    argv = list(sys.argv[1:] if argv is None else argv)
    plain = '--table' in argv
    words = [a for a in argv if a != '--table']
    try:
        if words[:1] == ['survey'] and set(words[1:]) <= {'--isle'}:
            if '--isle' in words: return isle(io, plain)
            doc = local_survey(io)
            if plain: print_machine(io, io.machine() or 'this machine', doc, network_links(io)); return 0
            return _answer(io, 'storage.survey', True, readOnly=True, result=dict(doc, networkLinks=network_links(io)))
        if words == ['drive', 'list']:
            rows, _ = drives(io)
            profiles = read_profiles(io)
            if plain:
                print_machine(io, io.machine() or 'this machine', dict(drives=rows, sharedLinks=shared_links(rows, profiles), volumes=[],
                              anonymousVolumes=dict(count=0), totals=dict(sizeBytes=sum(d['sizeBytes'] for d in rows),
                              freeBytes=sum(d['freeBytes'] for d in rows), volumeBytes=0)))
                return 0
            return _answer(io, 'storage.drive.list', True, readOnly=True, result=dict(drives=rows, sharedLinks=shared_links(rows, profiles)))
        if words[:2] == ['drive', 'measure'] and len(words) >= 3:
            return _measure(io, words[2:], plain)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return _answer(io, 'storage.' + '.'.join(words[:2]), False, error=str(exc) or exc.__class__.__name__)
    io.say(USAGE)
    return 2


def _measure(io, words, plain):
    op = 'storage.drive.measure'
    seconds = 9
    if '--seconds' in words:
        i = words.index('--seconds')
        try: seconds = int(words[i + 1])
        except (IndexError, ValueError): return _answer(io, op, False, error='--seconds needs a whole number')
        del words[i:i + 2]
        if not 3 <= seconds <= 120: return _answer(io, op, False, error='--seconds must be 3..120')
    if len(words) != 1: io.say(USAGE); return 2
    if not io.is_root(): return _answer(io, op, False, error='Measuring reads the raw drive: run it with sudo.')
    profiles = read_profiles(io)
    rows, _ = drives(io, profiles)
    chosen = rows if words[0] == '--all' else [d for d in rows if words[0] in (d['name'], d['id'])]
    if not chosen: return _answer(io, op, False, error='No drive %s here. Drives: %s.' % (words[0], ', '.join(d['name'] for d in rows)))
    done = []
    for d in chosen:
        if plain: io.say('Measuring %s (%s, %s), %d s, reads only ...' % (d['name'], d['model'] or 'model not known', d['link']['rate'], seconds))
        d['measured'] = measure(io, d, seconds)
        if d['id']: profiles['drives'][d['id']] = d['measured']
        done.append(d)
    if words[0] == '--all':
        for s in shared_links(rows, profiles):
            members = [d for d in rows if (d['id'] or d['name']) in s['drives']]
            if plain: io.say('Measuring the %d drives on %s together ...' % (len(members), s['id']))
            profiles['sharedLinks'][s['id']] = measure_together(io, members, max(3, seconds // 3))
    kept = any(d['id'] for d in done)
    if kept: write_profiles(io, profiles)
    unkept = [d['name'] for d in done if not d['id']]
    if plain:
        print_machine(io, io.machine() or 'this machine', dict(drives=done, sharedLinks=shared_links(rows, profiles) if words[0] == '--all' else [],
                      volumes=[], anonymousVolumes=dict(count=0), totals=dict(sizeBytes=sum(d['sizeBytes'] for d in done),
                      freeBytes=sum(d['freeBytes'] for d in done), volumeBytes=0)))
        if unkept: io.say('Not kept (no serial, so it cannot be told apart later): %s.' % ', '.join(unkept))
        if any(d['measured']['disturbed'] for d in done):
            io.say('A drive marked disturbed was busy with other reads or writes during the run; its numbers are lower than it can do.')
        io.say('Kept in %s; the device report carries it from now on.' % io.profiles if kept else 'Nothing kept.')
        return 0
    return _answer(io, op, True, readOnly=False, result=dict(drives=done, kept=str(io.profiles) if kept else None, notKept=unkept))


if __name__ == '__main__':
    sys.exit(main())
