#!/usr/bin/env python3
"""Unprivileged tests for release_run.py: fake Deps, temp dirs, no network, no docker, no sudo."""
import copy, fcntl, json, os, subprocess, sys, tempfile, time, traceback
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_run as rr
import release_intake as ri
import release_offer as ro

class NoIntake(ri.IntakeIO):
    """A core that cannot read its certificate authority or its router. Nothing here reaches a network, docker or
    systemd. (test-release-intake.py puts a fixture isle behind the same methods.)"""
    def members(self): return None
    def claims(self): return None
    def leases(self): return None
    def lease_of(self, leases, device): return None
    def fetch(self, domain, address, path, dest, limit, max_time=60): return 'no network in this test'
    def timer(self, on): return False
    def sleep(self, seconds): pass

class NoOffer(ro.OfferIO):
    """A member that is not paired and runs no agent. Nothing here reaches docker or a script."""
    def enrolled_device(self): return None
    def agent_image(self): return None
    def serving(self, name): return False
    def deploy(self, name, domain, compose_file): return 1, 'no docker in this test'
    def undeploy(self, name): return 0, ''
    def sleep(self, seconds): pass



def ossl(*args):
    p = subprocess.run(['openssl'] + [str(a) for a in args], capture_output=True, text=True)
    assert p.returncode == 0, (args, p.stderr)
    return p.stdout

class Pki:
    """A throw-away isle CA made with the real openssl: root (ca_dir layout) plus an intermediate, as certs.sh mints them."""
    def __init__(self, name):
        self.dir = Path(tempfile.mkdtemp(prefix='pki-' + name + '-'))
        ossl('ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', self.dir / 'root_ca_key')
        ossl('req', '-x509', '-new', '-key', self.dir / 'root_ca_key', '-sha256', '-days', 3650, '-subj', '/CN=Test Root ' + name,
             '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:1', '-addext', 'keyUsage=critical,keyCertSign,cRLSign', '-out', self.dir / 'isle-root.crt')
        self.int_key, self.int_crt = self.leaf('int', '/CN=Test Intermediate', 'basicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n', root=True)

    def leaf(self, name, subj, ext, root=False):
        """A key + certificate issued by the root (root=True) or by the intermediate."""
        key, csr, crt, extf = (self.dir / (name + s) for s in ('.key', '.csr', '.crt', '.ext'))
        ossl('ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', key)
        ossl('req', '-new', '-key', key, '-subj', subj, '-out', csr)
        extf.write_text(ext)
        ca, cak = (self.dir / 'isle-root.crt', self.dir / 'root_ca_key') if root else (self.int_crt, self.int_key)
        ossl('x509', '-req', '-in', csr, '-CA', ca, '-CAkey', cak, '-set_serial', '0x' + os.urandom(8).hex(), '-days', 365, '-sha256', '-extfile', extf, '-out', crt)
        return key, crt

APPROVAL_EXT = 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=codeSigning\n'
PKI, OTHER_PKI = Pki('main'), Pki('other')


APP, VER = 'board-engines', '2026.11.15-2'
IMG = 'sha256:' + '8c' * 32
MANIFEST = json.dumps({'compose': {'url': 'https://apt.isle/catalog/c.yml'},
                       'images': [{'archive': {'url': 'https://apt.isle/catalog/i.tar'}}]}, sort_keys=True).encode()
MSHA = rr.sha256_bytes(MANIFEST)
MURL = 'https://apt.isle/catalog/%s/%s/%s.json' % (APP, VER, MSHA)
OLDSHA = 'a' * 64
RELID = 'b' * 64


def make_packet(root, steps=None, devices=None, verify=None, mutate=None, sums_skip=(), publish=True):
    d = Path(root) / 'packet'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'compose.yml').write_text('services: {}\n')
    (d / 'release.json').write_text(json.dumps({'schemaVersion': 1, 'name': APP, 'version': VER, 'compose': {'source': 'compose.yml'}}))
    doc = {'schemaVersion': 1, 'name': 'test run',
           'publish': [{'kind': 'catalog', 'release': 'release.json'}] if publish else [],
           'devices': devices if devices is not None else {'core1': steps if steps is not None else [
               {'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA, 'expectImageDigest': IMG}],
               'member1': [{'verb': 'update-apply', 'releaseId': RELID}]},
           'verify': verify if verify is not None else [
               {'url': 'https://board-engines.isle/capability'},
               {'url': 'https://twin.board-engines.isle/health', 'expectJsonContains': {'ok': True}}]}
    if mutate: mutate(doc)
    (d / 'release-run.json').write_text(json.dumps(doc))
    write_sums(d, sums_skip)
    return d


def write_sums(d, skip=()):
    """SHA256SUMS over every regular file under d (as `sha256sum` of the packet would), minus `skip`."""
    names = sorted(str(p.relative_to(d)) for p in d.rglob('*') if p.is_file() and not p.is_symlink() and p.name != 'SHA256SUMS')
    lines = ['%s  %s' % (rr.sha256_file(d / n), n) for n in names if n not in skip]
    (d / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')

DEBS = {'isle-mesh-cli_1.deb': b'cli-bytes', 'isle-app-store_1.deb': b'store-bytes', 'polari-shell-core_1.deb': b'shell-bytes'}
RT_ARCHIVE = b'image-archive-bytes'
RT_URL = 'https://apt.isle/runtime/%s.tar' % rr.sha256_bytes(RT_ARCHIVE)
def runtime_doc():
    row = lambda c: {'container': c, 'image': {'ref': c + ':1', 'configDigest': 'sha256:' + '1' * 64, 'archive': {'source': 'images/backend.tar'}}}
    return {'runtimes': {'core': [row('prf-isle-backend')], 'remote': [row('prf-isle-backend'), row('isle-remote-agent')]}}

def add_debs(doc, d, names=None, entry=True):
    (d / 'debs').mkdir(exist_ok=True)
    for n in (names or DEBS): (d / 'debs' / n).write_bytes(DEBS.get(n, b'x'))
    if entry: doc['publish'].append({'kind': 'debs', 'dir': 'debs'})

def add_runtime(doc, d, manifest=None, entry=True):
    (d / 'runtime').mkdir(exist_ok=True); (d / 'runtime' / 'images').mkdir(exist_ok=True)
    (d / 'runtime' / 'images' / 'backend.tar').write_bytes(RT_ARCHIVE)
    (d / 'runtime' / 'manifest.json').write_text(json.dumps(manifest or runtime_doc()))
    if entry: doc['publish'].append({'kind': 'runtime', 'manifest': 'runtime/manifest.json'})

DEPS = {'libfoo_1_amd64.deb': b'foo-bytes', 'libbar_2%3a1_all.deb': b'bar-bytes'}     # a real set has names with an encoded colon
DEPS_DIR = 'dependencies/ubuntu-22.04'
def add_deps(doc, d, system='ubuntu-22.04', entry=True):
    """A dependency set as the suite's offline builder leaves one: the packages, the file that names the system, and notes."""
    full = d / DEPS_DIR; full.mkdir(parents=True, exist_ok=True)
    for n, b in DEPS.items(): (full / n).write_bytes(b)
    (full / 'CLOSURE_URIS.txt').write_text('where the packages came from\n')
    for name in ([system] if isinstance(system, str) else system): (full / (name + '.txt')).write_text(name + '\n')
    if entry: doc['publish'].append({'kind': 'dependencies', 'dir': DEPS_DIR})

def full_packet(t, **kw):
    """catalog + runtime + debs, listed in the WRONG order on purpose; core and member1 both update to "published"."""
    d = Path(t) / 'packet'
    def mutate(doc):
        doc['publish'].clear()
        add_debs(doc, d); add_runtime(doc, d); doc['publish'].insert(0, {'kind': 'catalog', 'release': 'release.json'})
        doc['devices'] = {'core1': [{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA},
                                    {'verb': 'update-apply', 'releaseId': 'published'}],
                          'member1': [{'verb': 'update-apply', 'releaseId': 'published'}]}
        if kw.get('mutate'): kw['mutate'](doc)
    return make_packet(t, mutate=mutate, **{k: v for k, v in kw.items() if k != 'mutate'})


class Fake(rr.Deps):
    """Scripted world. now/time are a fake clock that sleep() advances."""
    def calm(self): self.calmed = getattr(self, 'calmed', 0) + 1; return 0   # the real one reads /proc/pressure
    def __init__(self, root, mode='core', device='core1'):
        self.clock, self.said, self.argv, self.events, self.reports = time.time() + 3600, [], [], [], []
        self.root, self.ca_dir, self.approval_dir = Path(root), PKI.dir, Path(root) / 'approval'
        self.device_list = [{'name': 'core1', 'agent_mode': 'core', 'is_mock': False}, {'name': 'member1', 'agent_mode': 'remote', 'is_mock': False},
                            {'name': 'member2', 'agent_mode': 'remote', 'is_mock': False}, {'name': 'mock1', 'agent_mode': 'remote', 'is_mock': True}]
        self.member_state, self.fact_run, self.devices_unreadable = {}, None, False
        self.polari_dir = Path(root) / 'polari'
        self.free, self.texts, self.runtime_published, self.apt_rc, self.runtime_rc = 10 ** 12, {}, None, 0, 0
        self.new_release, self.release_after, self.assets_after, self.missing_urls = 'ab' * 32, 0, 0, set()
        self.notice_stale, self.allow_module, self.module_writes, self.on_publish = False, False, True, None
        self.runs_dir = Path(root) / 'runs'
        self.setting_file, self.notice_setting_fails, self.updates_down = Path(root) / 'release' / 'start-setting.json', False, False
        self._mode, self._device, self.root_user, self.answer = mode, device, True, True
        self.notice = {'id': 'x' * 64, 'packages': [1], 'command': 'keep me'}
        self.files = {}
        self.descriptor_after = 0            # seconds until the descriptor names the new manifest
        self.assets_ok = True
        self.update_rcs, self.status_retryable, self.install_rc = [0], True, 0
        self.status_state, self.notice_fail_until, self.instance = 'failed', 0, None
        self.status_stage = None
        self.modules_ok_after, self.updates_body, self.http_log = 0, None, []
        self.apt_ok_after = 0                                  # apt.isle away until then (its device following too)
        self.catalog_needs_update = False                      # the backend knows the app only after this device's update
        self.modules_stuck = ()
        self.inspect_image, self.publish_rc = IMG, 0
        self.deps_rc, self.deps_published, self.deps_after, self.deps_unlisted, self.deps_wrong, self.deps_others = 0, None, 0, set(), {}, []
        self.t0 = self.clock
        self.wait_limit, self.poll_interval, self.modules_limit = 900, 15, 300
        self.intake_io, self.offer_io = NoIntake(), NoOffer()
        self.intake_io.dir, self.offer_io.home = Path(root) / 'intake', Path(root) / 'offer'

    def say(self, line=''): self.said.append(line)
    def time(self): return self.clock
    def sleep(self, s): self.clock += s
    def now(self): return 'T%d' % int(self.clock - self.t0)
    def is_root(self): return self.root_user
    def mode(self): return self._mode
    def device(self): return self._device
    def confirm(self, prompt): self.events.append('confirm'); return self.answer
    def read_json(self, path): return copy.deepcopy(self.files[str(path)]) if str(path) in self.files else super().read_json(path) if str(path).startswith(str(self.runs_dir)) else None
    def read_notice(self): return copy.deepcopy(self.notice)
    def write_notice_run(self, record):
        if self.clock - self.t0 < self.notice_fail_until: raise RuntimeError('backend container is restarting')
        self.events.append('notice'); self.notice['run'] = copy.deepcopy(record)
    def write_notice_setting(self, record):
        if self.notice_setting_fails: raise RuntimeError('backend container is restarting')
        self.events.append('notice-setting'); self.notice['startSetting'] = copy.deepcopy(record)
    def write_notice_intake(self, record):
        if getattr(self, 'notice_intake_fails', 0) > 0: self.notice_intake_fails -= 1; raise RuntimeError('backend container is restarting')
        self.notice['intake'] = copy.deepcopy(record)
    def journal_allows(self, args): return self.allow_module
    def free_bytes(self, path): return self.free
    def read_text(self, path): return self.texts.get(str(path))
    def preload(self): pass
    def installed_instances(self, app):
        out = {}
        for path, rec in self.files.items():
            if path.startswith('/etc/isle-mesh/apps/') and path.endswith('/release.json') and rec.get('name') == app:
                out[path.split('/')[4]] = copy.deepcopy(rec)
        return out

    def run(self, argv, stream=False, timeout=None):
        self.argv.append(list(argv))
        joined = ' '.join(argv)
        if argv[0] == 'openssl': return super().run(argv, stream, timeout)
        if argv[:2] == ['systemctl', 'start']: self.reports.append(list(argv)); return 0, ''
        if argv[0] == 'bash' and argv[1].endswith('dns-reconcile.sh'): self.events.append('dns-reconcile'); return 0, ''
        if argv[0] == 'bash' and argv[1].endswith('update.sh') and argv[2] == 'publish-runtime':
            self.events.append('publish-runtime'); self.publish_argv = getattr(self, 'publish_argv', []) + [argv]
            if self.runtime_rc: return self.runtime_rc, 'boom'
            m = json.loads(Path(argv[3]).read_text()); rows = {}
            for mode, items in m['runtimes'].items():
                rows[mode] = [{'container': i['container'], 'image': dict(i['image'], archive={'url': RT_URL, 'sha256': 'f' * 64, 'size': 5})} for i in items]
            self.runtime_published = rows
            if self.on_publish: self.on_publish('runtime')
            return 0, 'Runtime artifacts published.\n'
        if argv[0] == 'bash' and argv[1].endswith('apt-repo.sh') and argv[2:5] == ['publish', '--only-dependencies', '--dependencies-from']:
            self.events.append('publish-dependencies'); self.publish_argv = getattr(self, 'publish_argv', []) + [argv]
            if self.deps_rc: return self.deps_rc, 'boom'
            if self.on_publish: self.on_publish('dependencies')
            folder = Path(argv[5]); names = sorted(os.listdir(folder))          # the release the core announces is left as it is
            self.deps_published = {n: rr.sha256_file(folder / n) for n in names if n.endswith('.deb')}
            self.deps_others = [n for n in names if not n.endswith('.deb')]
            return 0, 'ok\n'
        if argv[0] == 'bash' and argv[1].endswith('apt-repo.sh') and argv[2] == 'publish':
            self.events.append('publish-debs'); self.publish_argv = getattr(self, 'publish_argv', []) + [argv]
            if self.apt_rc: return self.apt_rc, 'boom'
            if self.on_publish: self.on_publish('debs')
            files = sorted(os.listdir(argv[4]))
            if not self.notice_stale:
                run = self.notice.get('run')
                self.notice = {'id': self.new_release, 'publishedAt': datetime.fromtimestamp(self.clock, timezone.utc).isoformat(),
                               'packages': [{'name': n, 'version': '1', 'sha256': 'c' * 64, 'file': files[i % len(files)]} for i, n in enumerate(('isle-app-store', 'isle-mesh-cli', 'polari-shell-core'))]}
                if self.runtime_published: self.notice['runtimes'] = copy.deepcopy(self.runtime_published)
                if run: self.notice['run'] = run
            return 0, 'ok\n'
        if 'operations.py run polari instance deploy' in joined:
            self.events.append('instance-deploy'); self.deploy_argv = list(argv[3:])
            opt = dict(zip(argv[6::2], argv[7::2]))
            if getattr(self, 'deploy_writes', True):
                base = self.polari_dir / opt['--name']
                self.files[str(base / 'deployment.json')] = {'name': opt['--name'], 'role': opt['--role'], 'modules': opt['--modules'],
                                                             'backend_url': opt.get('--backend-url') or 'https://api.%s.isle' % opt['--name']}
                self.texts[str(base / 'docker-compose.yml')] = 'POLARI_MODULES=' + getattr(self, 'deploy_compose', opt['--modules']) + '\n'
            return getattr(self, 'deploy_rc', 0), ('Operation: ' + 'a' * 32 + '\n') if getattr(self, 'deploy_op', True) else ''
        if 'operations.py run polari module add' in joined:
            self.events.append('module-add'); self.module_argv = list(argv[3:])
            mod, inst = argv[6], argv[8]
            if self.module_writes:
                path = str(self.polari_dir / inst / 'deployment.json'); rec = self.files.get(path, {})
                rec['modules'] = ','.join(x for x in (rec.get('modules', ''), mod) if x); self.files[path] = rec
                self.texts[str(self.polari_dir / inst / 'docker-compose.yml')] = 'POLARI_MODULES=' + rec['modules'] + '\n'
            return 0, 'Operation: ' + 'e' * 32 + '\n'
        if 'operations.py run backup create' in joined:
            self.events.append('backup'); self.backup_argv = list(argv[3:])
            return getattr(self, 'backup_rc', 0), 'Operation: ' + 'b' * 32 + '\n'
        if 'operations.py run hotfix apply' in joined:
            self.events.append('hotfix'); self.hotfix_argv = list(argv[3:])
            return getattr(self, 'hotfix_rc', 0), 'Operation: ' + 'd' * 32 + '\n'
        if argv[0] == 'bash' and argv[2] == 'publish':
            self.events.append('publish')
            self.publish_argv = getattr(self, 'publish_argv', []) + [argv]
            if self.on_publish: self.on_publish('catalog')
            if self.publish_rc: return self.publish_rc, 'boom'
            self.published_at = self.clock
            return 0, json.dumps({'name': APP, 'release': {'url': MURL, 'sha256': MSHA, 'size': len(MANIFEST)}}) + '\n'
        if 'operations.py run store install' in joined:
            self.events.append('install')
            if not self.install_rc:
                self.files['/etc/isle-mesh/apps/%s/release.json' % (self.instance or argv[5])] = {'name': argv[5], 'version': VER, 'manifestSha256': MSHA}
            return self.install_rc, 'Operation: ' + 'c' * 32 + '\n'
        if 'operations.py run update apply' in joined:
            self.events.append('update')
            rc = self.update_rcs.pop(0)
            return rc, 'Operation: ' + 'd' * 32 + '\n'
        if 'operations.py retry' in joined and argv[-1] == 'c' * 32:     # the store install's operation, retried
            self.events.append('retry')
            rc = self.install_retry_rcs.pop(0) if getattr(self, 'install_retry_rcs', None) else self.install_rc
            if not rc: self.files['/etc/isle-mesh/apps/%s/release.json' % (self.instance or APP)] = {'name': APP, 'version': VER, 'manifestSha256': MSHA}
            return rc, 'Operation: ' + 'c' * 32 + '\n'
        if 'operations.py retry' in joined:
            self.events.append('retry')
            if hasattr(self, 'deploy_retry_rc'): self.retry_argv = list(argv); return self.deploy_retry_rc, 'Operation: ' + 'a' * 32 + '\n'
            rc = self.update_rcs.pop(0)
            return rc, 'Operation: ' + 'd' * 32 + '\n'
        if 'operations.py status' in joined:
            return 0, json.dumps(dict({'state': self.status_state, 'retryable': self.status_retryable}, **({'stage': self.status_stage} if self.status_stage else {})))
        if argv[:2] == ['docker', 'ps']: return 0, 'cont1\n'
        if argv[:2] == ['docker', 'inspect']: return 0, self.inspect_image + '\n'
        raise AssertionError('unexpected command ' + joined)

    def http(self, url, head=False):
        self.http_log.append((url, head))
        age = self.clock - self.t0
        if self.updates_down and url.endswith('/api/islemesh/updates'): return 0, b'no answer'
        if url == 'https://apt.isle/InRelease': return (200, b'') if age >= self.apt_ok_after else (0, b'connection refused')
        if url.endswith('/api/islemesh/catalog/' + APP):
            if self.catalog_needs_update and not any(c[-3:-1] == ['update', 'apply'] for c in self.argv): return 404, b'{"ok": false}'
            sha = MSHA if age >= self.descriptor_after else OLDSHA
            return 200, json.dumps({'ok': True, 'entry': {'install_plan': {'release': {'sha256': sha, 'url': MURL}}}}).encode()
        if url == MURL: return 200, b'' if head else MANIFEST
        if url.endswith('/c.yml') or url.endswith('/i.tar'): return (200 if self.assets_ok else 404), b''
        if url.endswith('/api/islemesh/devices'):
            if self.devices_unreadable: return 503, b''
            rid, out = (self.notice.get('run') or {}).get('runId'), []
            for d in self.device_list:
                e = copy.deepcopy(d); st = self.member_state.get(d['name'], 'done')
                e.setdefault('last_seen', datetime.fromtimestamp(self.clock, timezone.utc).isoformat())   # reporting now unless a test says otherwise
                st = st(age) if callable(st) else st
                if st and rid and d.get('agent_mode') == 'remote':
                    e['capability_evidence'] = {'facts': {'isle.release_run': {'status': 'observed', 'value': json.dumps(
                        {'runId': self.fact_run or rid, 'serial': 1, 'state': st, 'step': 'step text', 'updatedAt': 'x'})}}}
                out.append(e)
            return 200, json.dumps({'ok': True, 'devices': out}).encode()
        if url == 'https://apt.isle/deps/jammy/InRelease': return (404 if self.deps_published is None else 200), b''
        if url.startswith('https://apt.isle/deps/'):
            if url != 'https://apt.isle/deps/jammy/Packages' or self.deps_published is None or age < self.deps_after: return 404, b''
            return 200, ''.join('Package: p\nFilename: ./%s\nSHA256: %s\nDescription: one line\n and: another\n\n' % (n, self.deps_wrong.get(n, sha))
                                for n, sha in self.deps_published.items() if n not in self.deps_unlisted).encode()
        if url.endswith('/api/modules/status'):
            if not url.startswith('https://api.polari.isle/'):                   # a member's own instance: the modules its compose file names
                names = next((rr.compose_modules(v) for k, v in self.texts.items() if k.endswith('docker-compose.yml')), '').split(',')
                up = age >= self.modules_ok_after
                return 200, json.dumps({'ok': up, 'modules': {n: {'status': 'online' if up and n not in self.modules_stuck else 'loading'} for n in names}}).encode()
            return 200, json.dumps({'ok': age >= self.modules_ok_after}).encode()
        if url.endswith('/api/islemesh/updates') and self.notice.get('packages') and self.notice['packages'] != [1]:
            n = copy.deepcopy(self.notice)
            if age < self.release_after: n['id'] = 'old' + n['id'][3:]
            return 200, json.dumps({'ok': True, 'release': n}).encode()
        if url in self.missing_urls: return 404, b''
        if url.startswith('https://apt.isle/') and (url.endswith('.deb') or '/runtime/' in url): return (200 if age >= self.assets_after else 404), b''
        if url.endswith('/api/islemesh/updates'):
            extra = {k: self.notice[k] for k in ('startSetting', 'intake', 'identityProvider') if k in self.notice}
            return 200, json.dumps({'ok': True, 'release': {'id': 'r', **extra, **({'run': self.updates_body} if self.updates_body else {})}}).encode()
        if url == 'https://board-engines.isle/capability': return 200, b'{}'
        if url == 'https://twin.board-engines.isle/health': return 200, b'{"ok": true, "x": 1}'
        return 404, b''


RESULTS = []
def test(fn):
    try:
        fn(); RESULTS.append((fn.__name__, None)); print('PASS ' + fn.__name__)
    except Exception:
        RESULTS.append((fn.__name__, traceback.format_exc())); print('FAIL ' + fn.__name__ + '\n' + traceback.format_exc())
    return fn

def tmp(): return tempfile.TemporaryDirectory()
def refused(deps): return [l for l in deps.said if l.startswith('REFUSED')]
PUBS = [{'app': APP, 'version': VER, 'manifestSha256': MSHA, 'url': MURL}]
def signer(f):
    """A core-side Deps sharing f's CA, device list and clock but with its own approval key and serial."""
    s = Fake(f.root, 'core', 'core1')
    s.approval_dir, s.runs_dir, s.clock, s.device_list = f.root / 'signer-approval', f.root / 'signer-runs', f.clock, f.device_list
    return s

def announce(f, pk, devices=None):
    """The record a real core would publish (properly signed), for follow tests."""
    s = signer(f)
    approval, _ = rr.make_approval(s, pk.run_id, PUBS, devices if devices is not None else rr.resolve_devices(s, pk.doc, 'core1'))
    return {'runId': pk.run_id, 'name': 'test run', 'createdAt': 'T0', 'devices': pk.doc['devices'], 'verify': pk.doc['verify'],
            'publications': PUBS, 'record': pk.record, 'approval': approval}

def forged(f, pk, key, cert, serial=None, **over):
    """An announcement whose approval is signed by `key` (any key) with `cert` (any certificate text); payload fields overridable."""
    payload = {'type': 'isle-release-approval', 'version': 1, 'runId': pk.run_id, 'serial': serial or int(f.clock) + 5, 'approvedAt': rr.stamp(f.clock),
               'expiresAt': rr.stamp(f.clock + 86400 * 30), 'publications': PUBS, 'devices': ['core1', 'member1'], 'releaseId': None}
    payload.update(over)
    text = rr.canonical(payload)
    pf = f.root / 'forged-payload'; pf.write_text(text)
    ossl('dgst', '-sha256', '-sign', key, '-out', f.root / 'forged-sig', pf)
    import base64
    a = announce(f, pk)
    a['approval'] = {'payload': text, 'signature': base64.b64encode((f.root / 'forged-sig').read_bytes()).decode(), 'certificate': cert if 'BEGIN CERTIFICATE' in str(cert) else Path(cert).read_text()}
    return a

def good_key(f):
    """The key/cert of a legitimate approval (as the core's signer would have)."""
    s = signer(f); rr.ensure_approval_key(s)
    return s.approval_dir / 'key.pem', s.approval_dir / 'cert.pem'


# ---- check / validation
@test
def valid_packet_check():
    with tmp() as t:
        d = make_packet(t); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 0, f.said
        text = '\n'.join(f.said)
        assert 'Device core1' in text and 'install app board-engines' in text and 'Run id:' in text and 'Packet is valid' in text

def expect_refusal(label, build, needle):
    with tmp() as t:
        d = build(t); f = Fake(t)
        code = rr.main(['check', str(d)], f)
        assert code != 0 and needle in ' '.join(f.said), '%s: %s %s' % (label, code, f.said)

@test
def refuse_unknown_key(): expect_refusal('key', lambda t: make_packet(t, mutate=lambda d: d.update(extra=1)), 'unknown key')
@test
def refuse_unknown_step_key():
    expect_refusal('stepkey', lambda t: make_packet(t, steps=[{'verb': 'update-apply', 'releaseId': RELID, 'x': 1}]), 'unknown key')
@test
def refuse_unknown_verb(): expect_refusal('verb', lambda t: make_packet(t, steps=[{'verb': 'rm-rf'}]), 'unknown step verb')
@test
def refuse_unknown_publish_kind():
    expect_refusal('kind', lambda t: make_packet(t, mutate=lambda d: d['publish'].append({'kind': 'shell', 'release': 'x'})), 'unknown kind')
@test
def refuse_bad_sha():
    expect_refusal('sha', lambda t: make_packet(t, steps=[{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': 'ABC'}]), 'manifestSha256')
@test
def refuse_bad_release_id(): expect_refusal('relid', lambda t: make_packet(t, steps=[{'verb': 'update-apply', 'releaseId': 'f' * 63}]), 'releaseId')
@test
def refuse_bad_app_name():
    expect_refusal('app', lambda t: make_packet(t, steps=[{'verb': 'store-install', 'app': 'Bad App', 'version': VER, 'manifestSha256': MSHA}]), 'app')
@test
def refuse_bad_version():
    expect_refusal('ver', lambda t: make_packet(t, steps=[{'verb': 'store-install', 'app': APP, 'version': '1 2', 'manifestSha256': MSHA}]), 'version')
@test
def refuse_path_escape():
    expect_refusal('esc', lambda t: make_packet(t, mutate=lambda d: d['publish'].__setitem__(0, {'kind': 'catalog', 'release': '../release.json'})), 'leaves the packet')
def two_apps(t, second='two', escape=None):
    """The packet of make_packet plus a second store app in a folder of its own."""
    d = make_packet(t)
    (d / 'apps/two').mkdir(parents=True); (d / 'apps/two/compose.yml').write_text('services: {two: {}}\n')
    (d / 'apps/two/release.json').write_text(json.dumps({'schemaVersion': 1, 'name': second, 'version': VER, 'compose': {'source': escape or 'compose.yml'}}))
    doc = json.loads((d / 'release-run.json').read_text()); doc['publish'].append({'kind': 'catalog', 'release': 'apps/two/release.json'})
    (d / 'release-run.json').write_text(json.dumps(doc)); write_sums(d)
    return d
@test
def a_packet_holds_several_store_apps_each_in_its_own_folder():
    with tmp() as t:
        pk = rr.load_packet(two_apps(t))
        assert [(p['app'], p['path']) for p in pk.publications] == [(APP, 'release.json'), ('two', 'apps/two/release.json')]
        assert {'compose.yml', 'apps/two/compose.yml', 'apps/two/release.json'} <= set(pk.files)   # each source beside its own release.json
    expect_refusal('twice', lambda t: two_apps(t, second=APP), 'names the store app %s twice' % APP)
    expect_refusal('up', lambda t: two_apps(t, escape='../../compose.yml'), 'leaves the packet')
@test
def refuse_absolute_path():
    expect_refusal('abs', lambda t: make_packet(t, mutate=lambda d: d['publish'].__setitem__(0, {'kind': 'catalog', 'release': '/etc/passwd'})), 'leaves the packet')
@test
def refuse_symlink_out():
    def build(t):
        d = make_packet(t)
        outside = Path(t) / 'outside.json'; outside.write_text((d / 'release.json').read_text())
        (d / 'release.json').unlink(); os.symlink(outside, d / 'release.json')
        return d
    expect_refusal('symlink', build, 'leaves the packet')
@test
def refuse_file_missing_from_sums(): expect_refusal('sums', lambda t: make_packet(t, sums_skip=('release.json',)), 'not listed in SHA256SUMS')
@test
def refuse_source_missing_from_sums(): expect_refusal('src', lambda t: make_packet(t, sums_skip=('compose.yml',)), 'not listed in SHA256SUMS')
@test
def refuse_checksum_mismatch():
    def build(t):
        d = make_packet(t); (d / 'compose.yml').write_text('changed'); return d
    expect_refusal('mismatch', build, 'checksum mismatch')
@test
def refuse_non_https(): expect_refusal('http', lambda t: make_packet(t, verify=[{'url': 'http://board-engines.isle/'}]), 'https://')
@test
def refuse_non_isle_host(): expect_refusal('host', lambda t: make_packet(t, verify=[{'url': 'https://example.com/'}]), '.isle host')
@test
def old_runtime_placeholder_is_a_packet_error():
    with tmp() as t:
        d = make_packet(t, mutate=lambda doc: doc.update(publish=[{'kind': 'runtime', 'releaseId': RELID}])); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'unknown key' in ' '.join(f.said)

@test
def run_id_stable_and_changes():
    with tmp() as t:
        d = make_packet(t); a = rr.load_packet(d).run_id; assert a == rr.load_packet(d).run_id
        (d / 'compose.yml').write_text('different'); write_sums(d)
        b = rr.load_packet(d).run_id; assert b != a
        doc = json.loads((d / 'release-run.json').read_text()); doc['name'] = 'other'
        (d / 'release-run.json').write_text(json.dumps(doc)); write_sums(d)
        assert rr.load_packet(d).run_id not in (a, b)


# ---- core run
@test
def core_run_happy_path_order_and_notice():
    with tmp() as t:
        d = make_packet(t); f = Fake(t)
        assert rr.main(['run', str(d)], f) == 0, f.said
        assert f.events == ['confirm', 'publish', 'install', 'notice'], f.events
        assert f.notice['command'] == 'keep me' and f.notice['packages'] == [1] and f.notice['id'] == 'x' * 64
        run = f.notice['run']
        assert run['runId'] == rr.load_packet(d).run_id and run['publications'] == [{'app': APP, 'version': VER, 'manifestSha256': MSHA, 'url': MURL}]
        assert rr.run_id_of(run['record']) == run['runId']
        rid = run['runId']; receipt = json.loads((f.runs_dir / rid / 'receipt.json').read_text())
        assert receipt['state'] == 'done' and [s['verb'] for s in receipt['steps']] == ['publish', 'wait-served', 'store-install', 'announce']
        assert receipt['steps'][2]['operationId'] == 'c' * 32 and len(receipt['verify']) == 2 and all(v['state'] == 'done' for v in receipt['verify'])
        assert oct((f.runs_dir / rid / 'receipt.json').stat().st_mode & 0o777) == '0o644'     # readable like the operations journal; it holds no secret
        assert any('sudo isle release follow' in l and 'member1' in l for l in f.said)

@test
def run_needs_root_and_core():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.root_user = False
        assert rr.main(['run', str(d)], f) == 1 and 'sudo isle release run' in ' '.join(f.said) and not f.argv
        f = Fake(t, mode='remote'); assert rr.main(['run', str(d)], f) == 1 and 'core only' in ' '.join(f.said)
        f = Fake(t); f.answer = False; assert rr.main(['run', str(d)], f) == 1 and not f.argv

@test
def wait_served_waits_on_old_sha_then_proceeds():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.descriptor_after = 100
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        waits = [l for l in f.said if l.startswith('wait-served') and 'still missing' in l]
        assert waits and 'names ' + OLDSHA[:12] in waits[0], f.said
        assert f.events.index('install') > f.events.index('publish')
        # the wait that said "still missing" says so when it is over, once, after its last waiting line
        solved = [l for l in f.said if l.startswith('wait-served') and 'resolved after' in l]
        assert len(solved) == 1 and 'Everything it waited for is there now.' in solved[0], f.said
        assert f.said.index(solved[0]) > f.said.index(waits[-1]), f.said

@test
def a_wait_that_found_everything_at_once_says_nothing():
    with tmp() as t:
        d = make_packet(t); f = Fake(t)
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert not [l for l in f.said if 'still missing' in l or 'resolved after' in l], f.said

@test
def wait_served_refuses_on_timeout_without_installing():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.descriptor_after = 10 ** 6
        assert rr.main(['run', str(d), '--yes'], f) == 1
        assert 'install' not in f.events and 'update' not in f.events and 'notice' not in f.events
        line = refused(f)[0]; assert 'wait-served' in line and 'never appeared' in line and OLDSHA[:12] in line, line
        rid = rr.load_packet(d).run_id
        assert json.loads((f.runs_dir / rid / 'receipt.json').read_text())['state'] == 'refused'

@test
def wait_served_needs_assets_too():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.assets_ok = False
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'c.yml answers 404' in refused(f)[0]

@test
def store_install_refuses_when_descriptor_names_another_sha():
    # The 02:18Z fault: a member installed the previous version right after publish.
    with tmp() as t:
        steps = [{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA}]
        d = make_packet(t, steps={'member1': steps} and None, devices={'member1': steps}); f = Fake(t, 'remote', 'member1'); f.descriptor_after = 10 ** 6
        pk = rr.load_packet(d); f.updates_body = announce(f, pk)
        assert rr.main(['follow', '--yes'], f) == 1
        assert 'install' not in f.events and 'never appeared' in refused(f)[0], f.said

@test
def store_install_checks_version_and_image():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.inspect_image = 'sha256:' + 'e' * 64
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'does not run the admitted image' in refused(f)[0] and 'c' * 32 in refused(f)[0]
        assert 'notice' not in f.events
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.install_rc = 1
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'store install failed' in refused(f)[0] and 'after 2 retries' in refused(f)[0]
        assert f.events.count('install') == 1 and f.events.count('retry') == rr.STORE_RETRIES, f.events
    with tmp() as t:                                         # not retryable: no retry
        d = make_packet(t); f = Fake(t); f.install_rc = 1; f.status_retryable = False
        assert rr.main(['run', str(d), '--yes'], f) == 1 and f.events.count('retry') == 0

@test
def a_store_install_that_failed_on_a_busy_device_waits_and_is_retried():
    # Release 107, 2026-12-22: cad-engines failed its install while the core was loaded, and answered a minute later.
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.install_rc = 1; f.install_retry_rcs = [0]
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert f.events.count('install') == 1 and f.events.count('retry') == 1
        assert any('retry 1 of 2' in s for s in f.said) and f.calmed >= 2, f.said    # calmed before the step and before the retry
        receipt = json.loads(next(f.runs_dir.glob('*/receipt.json')).read_text())
        assert any(s['verb'] == 'store-install' and s['state'] == 'done' and 'after 1 retry' in s['detail'] for s in receipt['steps']), receipt

@test
def update_apply_retries_exactly_once():
    steps = [{'verb': 'update-apply', 'releaseId': RELID}]
    with tmp() as t:
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.update_rcs = [1, 0]; f.modules_ok_after = 40
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert f.events.count('update') == 1 and f.events.count('retry') == 1
        assert any('backend modules/status' in l for l in f.said)       # it waited for the backend first
    with tmp() as t:
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.update_rcs = [1, 0]; f.apt_ok_after = 50
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert any('apt.isle/InRelease does not answer yet' in l for l in f.said)   # it waited for apt.isle before the retry
        assert f.events.count('retry') == 1
    with tmp() as t:
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.update_rcs = [1, 1, 0]
        assert rr.main(['run', str(d), '--yes'], f) == 1
        assert f.events.count('retry') == 1 and 'again on the one retry' in refused(f)[0] and 'd' * 32 in refused(f)[0]
    with tmp() as t:
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.update_rcs = [1]; f.status_retryable = False
        assert rr.main(['run', str(d), '--yes'], f) == 1 and f.events.count('retry') == 0

@test
def update_apply_skips_when_already_on_release():
    steps = [{'verb': 'update-apply', 'releaseId': RELID}]
    with tmp() as t:
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.files[rr.DESIRED_RELEASE] = {'id': RELID}
        assert rr.main(['run', str(d), '--yes'], f) == 0 and 'update' not in f.events
        rid = rr.load_packet(d).run_id
        assert 'already on ' + RELID in json.loads((f.runs_dir / rid / 'receipt.json').read_text())['steps'][0]['detail']

@test
def module_add_refuses_unbuilt():
    with tmp() as t:
        d = make_packet(t, devices={'core1': [{'verb': 'module-add', 'instance': 'polari-x', 'module': 'mod-a'}]}, publish=False); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 0
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'no journaled' in refused(f)[0]

@test
def failed_verify_fails_the_run():
    with tmp() as t:
        d = make_packet(t, verify=[{'url': 'https://twin.board-engines.isle/health', 'expectJsonContains': {'ok': False}}]); f = Fake(t)
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'verify' in refused(f)[0]

@test
def resume_skips_done_steps():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.install_rc = 1
        assert rr.main(['run', str(d), '--yes'], f) == 1
        f2 = Fake(t); f2.t0 = f2.clock                   # same runs dir, install now works
        assert rr.main(['run', str(d), '--yes'], f2) == 0, f2.said
        assert 'publish' not in f2.events
        assert f2.events.count('install') == 1 and 'notice' in f2.events
    with tmp() as t:                                         # fully done receipt: nothing re-runs
        d = make_packet(t); f = Fake(t); assert rr.main(['run', str(d), '--yes'], f) == 0
        f2 = Fake(t); f2.notice = f.notice; assert rr.main(['run', str(d), '--yes'], f2) == 0
        assert [e for e in f2.events if e in ('publish', 'install')] == [] and not any(a[:2] == ['bash', str(f2.scripts / 'store.sh')] for a in f2.argv)


# ---- follow
def follower(t, **kw):
    d = make_packet(t); pk = rr.load_packet(d)
    f = Fake(t, 'remote', kw.get('device', 'member1')); f.updates_body = announce(f, pk)
    return d, pk, f

@test
def follow_happy_path():
    with tmp() as t:
        d, pk, f = follower(t)
        assert rr.main(['follow', '--yes'], f) == 0, f.said
        assert f.events == ['update'] and 'install' not in f.events
        receipt = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())
        assert receipt['device'] == 'member1' and receipt['state'] == 'done'
        f2 = Fake(t, 'remote', 'member1'); f2.updates_body = f.updates_body; f2.runs_dir = f.runs_dir
        assert rr.main(['follow', '--yes'], f2) == 0 and not f2.events and 'already completed' in ' '.join(f2.said)

@test
def follow_refuses_wrong_run_id():
    with tmp() as t:
        d, pk, f = follower(t); f.updates_body['runId'] = '0' * 64
        assert rr.main(['follow', '--yes'], f) == 1 and 'does not match' in refused(f)[0] and not f.events
    with tmp() as t:                                         # steps tampered after hashing
        d, pk, f = follower(t); f.updates_body['record']['packet']['devices']['member1'][0]['releaseId'] = 'f' * 64
        f.updates_body['devices'] = f.updates_body['record']['packet']['devices']
        assert rr.main(['follow', '--yes'], f) == 1 and not f.events

@test
def follow_refuses_unnamed_device_and_missing_run():
    with tmp() as t:
        d, pk, f = follower(t, device='stranger')
        assert rr.main(['follow', '--yes'], f) == 1 and 'does not name this device' in refused(f)[0] and not f.events
        f = Fake(t, 'remote', 'member1'); assert rr.main(['follow', '--yes'], f) == 1 and 'no release run' in refused(f)[0]
        f = Fake(t, 'core'); f.updates_body = {}; assert rr.main(['follow', '--yes'], f) == 1 and 'member only' in refused(f)[0]

@test
def follow_star_device_and_confirmation():
    with tmp() as t:
        d = make_packet(t, devices={'*': [{'verb': 'update-apply', 'releaseId': RELID}]}); pk = rr.load_packet(d)
        f = Fake(t, 'remote', 'anyone'); f.device_list.append({'name': 'anyone', 'agent_mode': 'remote', 'is_mock': False})
        f.updates_body = announce(f, pk); f.answer = False
        assert rr.main(['follow'], f) == 1 and f.events == ['confirm']      # declined: nothing ran
        f.events.clear(); f.answer = True
        assert rr.main(['follow'], f) == 0 and f.events == ['confirm', 'update']

@test
def status_reads_receipts_and_notice():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); rr.main(['run', str(d), '--yes'], f)
        f.said.clear(); assert rr.main(['status'], f) == 0
        text = '\n'.join(f.said); assert 'done' in text and 'Announced by the core' in text and 'c' * 32 in text


# ---- safety properties
@test
def no_insecure_flags_and_no_shell():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.update_rcs = [0]
        rr.main(['run', str(d), '--yes'], f)
        argvs = [a for a in f.argv]
        assert argvs and all(isinstance(a, list) and all(isinstance(x, str) for x in a) for a in argvs)
        assert not any(x in ('-k', '--insecure') for a in argvs for x in a)
    src = Path(rr.__file__).read_text()
    assert 'shell=True' not in src and "'-k'" not in src and 'os.system' not in src
    assert '--insecure' not in src and '"-k"' not in src

@test
def real_deps_curl_argv_is_verified_tls():
    import subprocess
    seen = []
    real = subprocess.run
    def fake_run(argv, **kw):
        seen.append(argv)
        class P: stdout = b'body\n200'; stderr = b''; returncode = 0
        return P()
    subprocess.run = fake_run
    try:
        assert rr.Deps().http('https://api.polari.isle/x') == (200, b'body')
        rr.Deps().http('https://apt.isle/x', head=True)
    finally: subprocess.run = real
    for argv in seen:
        assert argv[0] == 'curl' and '--fail' in argv and '--silent' in argv and '--show-error' in argv and '--max-time' in argv
        assert '-k' not in argv and '--insecure' not in argv
    assert '--head' in seen[1]

@test
def packet_strings_are_data_not_shell():
    with tmp() as t:
        weird = 'x;touch pwned'
        try:
            d = make_packet(t, mutate=lambda doc: doc['publish'].__setitem__(0, {'kind': 'catalog', 'release': weird}))
        except Exception: d = None
        f = Fake(t)
        if d: assert rr.main(['run', str(d), '--yes'], f) == 1 and not f.argv and not (Path(t) / 'pwned').exists()
        assert not os.path.exists('pwned')


# ---- review additions
@test
def store_install_finds_a_renamed_instance_and_refuses_an_old_one():
    steps = [{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA, 'expectImageDigest': IMG}]
    with tmp() as t:                                         # store.sh named the local instance <app>-2
        d = make_packet(t, devices={'core1': steps}); f = Fake(t); f.instance = APP + '-2'
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert any('label=com.docker.compose.project=isle-%s-2' % APP in a for a in f.argv)
    with tmp() as t:                                         # the install left the PREVIOUS release in place
        d = make_packet(t, devices={'core1': steps}); f = Fake(t); f.install_rc = 0
        real = f.run
        def run(argv, stream=False, timeout=None):
            out = real(argv, stream, timeout)
            if 'install' in argv: f.files['/etc/isle-mesh/apps/%s/release.json' % APP] = {'name': APP, 'version': '2026.11.15-1', 'manifestSha256': OLDSHA}
            return out
        f.run = run
        assert rr.main(['run', str(d), '--yes'], f) == 1
        assert 'no local instance' in refused(f)[0] and '2026.11.15-1' in refused(f)[0] and 'notice' not in f.events

@test
def image_check_uses_what_the_installer_admitted():
    steps = [{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA, 'expectImageDigest': IMG}]
    config = 'sha256:' + '5a' * 32
    with tmp() as t:   # a host whose docker reports the config digest: admitted.json says so, the packet names the manifest digest
        d = make_packet(t, devices={'core1': steps}); f = Fake(t); f.inspect_image = config
        f.files['%s/%s/admitted.json' % (rr.ARTIFACTS, MSHA)] = {'manifestSha256': MSHA, 'images': {'ref': config}}
        f.files['%s/%s/manifest.json' % (rr.ARTIFACTS, MSHA)] = {'images': [{'manifestDigest': IMG, 'configDigest': config}]}
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
    with tmp() as t:   # the packet expects an image the published manifest does not name
        d = make_packet(t, devices={'core1': steps}); f = Fake(t)
        f.files['%s/%s/manifest.json' % (rr.ARTIFACTS, MSHA)] = {'images': [{'manifestDigest': 'sha256:' + '1' * 64, 'configDigest': config}]}
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'does not name it' in refused(f)[0]

@test
def verify_runs_only_where_it_proves_something():
    install = [{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA}]
    scoped = [{'url': 'https://board-engines.isle/capability', 'device': 'member1'}]
    with tmp() as t:   # the core has no steps: it must not judge the member's app before the member has followed
        d = make_packet(t, devices={'member1': install}, verify=scoped); f = Fake(t)
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert ('https://board-engines.isle/capability', False) not in f.http_log
        pk = rr.load_packet(d); m = Fake(t, 'remote', 'member1'); m.runs_dir = Path(t) / 'member-runs'; m.updates_body = f.notice['run']
        assert rr.main(['follow', '--yes'], m) == 0, m.said
        assert ('https://board-engines.isle/capability', False) in m.http_log
    with tmp() as t:   # a check may only name a device of this run
        d = make_packet(t, devices={'member1': install}, verify=[{'url': 'https://board-engines.isle/capability', 'device': 'elsewhere'}]); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'device must be one of' in refused(f)[0]

@test
def resume_of_a_failed_update_retries_the_same_operation():
    steps = [{'verb': 'update-apply', 'releaseId': RELID}]
    with tmp() as t:
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.update_rcs = [1, 1]
        assert rr.main(['run', str(d), '--yes'], f) == 1
        # packages are in and desired-release.json already names the release, but reconcile failed
        f2 = Fake(t); f2.files[rr.DESIRED_RELEASE] = {'id': RELID}; f2.update_rcs = [0]
        assert rr.main(['run', str(d), '--yes'], f2) == 0, f2.said
        assert f2.events.count('retry') == 1 and 'update' not in f2.events
        assert ['python3', str(f2.scripts / 'operations.py'), 'retry', 'd' * 32] in f2.argv
    with tmp() as t:   # the earlier operation had in fact succeeded: nothing is run again
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.update_rcs = [1, 1]
        assert rr.main(['run', str(d), '--yes'], f) == 1
        f2 = Fake(t); f2.status_state = 'succeeded'
        assert rr.main(['run', str(d), '--yes'], f2) == 0 and 'retry' not in f2.events and 'update' not in f2.events

@test
def announce_waits_for_a_restarting_backend():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.notice_fail_until = 40
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert any(l.startswith('announce') and 'restarting' in l for l in f.said) and 'run' in f.notice

@test
def notice_writer_keeps_keys_and_refuses_without_a_release():
    import subprocess
    with tmp() as t:
        env = dict(os.environ, DATABASE_PATH=str(Path(t) / 'db.sqlite')); notice = Path(t) / 'isle-release.json'
        p = subprocess.run([sys.executable, '-c', rr.NOTICE_WRITE], input='{"runId": "x"}', text=True, capture_output=True, env=env)
        assert p.returncode != 0 and not notice.exists(), 'must not create a notice holding only a run'
        notice.write_text(json.dumps({'id': 'i', 'packages': [1], 'command': 'c'}))
        p = subprocess.run([sys.executable, '-c', rr.NOTICE_WRITE], input='{"runId": "x"}', text=True, capture_output=True, env=env)
        assert p.returncode == 0, p.stderr
        assert json.loads(notice.read_text()) == {'id': 'i', 'packages': [1], 'command': 'c', 'run': {'runId': 'x'}}
        out = subprocess.run([sys.executable, '-c', rr.NOTICE_READ], text=True, capture_output=True, env=env).stdout
        assert json.loads(out)['run'] == {'runId': 'x'}

# ---- slice 2: approval, verification, auto follow, core wait, report_fact
def member(t, **kw):
    d = make_packet(t); pk = rr.load_packet(d)
    f = Fake(t, 'remote', kw.get('device', 'member1'))
    return d, pk, f

def nothing_ran(f, pk):
    assert not f.events and not (f.runs_dir / pk.run_id).exists(), (f.events, f.said)

def refused_by_approval(f, pk, needle=None, auto=False):
    code = rr.main(['follow'] + (['--auto'] if auto else ['--yes']), f)
    assert code == 1 and refused(f) and 'REFUSED: approval' in refused(f)[0], (code, f.said)
    if needle: assert needle in refused(f)[0], f.said
    nothing_ran(f, pk)

@test
def approval_good_is_accepted_and_executes():
    with tmp() as t:
        d, pk, f = member(t); f.updates_body = announce(f, pk)
        assert rr.main(['follow', '--yes'], f) == 0, f.said
        assert f.events == ['update']
        receipt = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())
        assert receipt['state'] == 'done' and type(receipt['serial']) is int
        acc = f.runs_dir / 'accepted-serial.json'
        assert json.loads(acc.read_text()) == {'serial': receipt['serial'], 'runId': pk.run_id} and oct(acc.stat().st_mode & 0o777) == '0o600'
        assert len(f.reports) == 1 and f.reports[0] == ['systemctl', 'start', '--no-block', 'isle-resource-report.service']

@test
def approval_payload_is_exact_canonical_text_and_signature_checks_with_openssl():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        ap = f.notice['run']['approval']; p = json.loads(ap['payload'])
        assert ap['payload'] == rr.canonical(p) and set(p) == {'type', 'version', 'runId', 'serial', 'approvedAt', 'expiresAt', 'publications', 'devices', 'releaseId'}
        assert p['releaseId'] is None and p['devices'] == ['core1', 'member1'] and p['publications'] == PUBS
        assert rr.unstamp(p['expiresAt']) - rr.unstamp(p['approvedAt']) == 30 * 86400
        import base64
        (t_ := Path(t)).joinpath('pl').write_text(ap['payload']); t_.joinpath('sg').write_bytes(base64.b64decode(ap['signature'])); t_.joinpath('c.pem').write_text(ap['certificate'])
        pub = ossl('x509', '-in', t_ / 'c.pem', '-noout', '-pubkey'); t_.joinpath('pub').write_text(pub)
        assert 'Verified OK' in ossl('dgst', '-sha256', '-verify', t_ / 'pub', '-signature', t_ / 'sg', t_ / 'pl')
        assert rr.cert_problem(f, t_ / 'c.pem', f.clock) is None

@test
def refuse_no_approval():
    with tmp() as t:
        d, pk, f = member(t); a = announce(f, pk); del a['approval']; f.updates_body = a
        refused_by_approval(f, pk, 'no signed approval')

@test
def refuse_payload_edited_after_signing():
    with tmp() as t:
        d, pk, f = member(t); a = announce(f, pk)
        a['approval']['payload'] = a['approval']['payload'].replace('"releaseId":null', '"releaseId":"' + 'e' * 64 + '"'); f.updates_body = a
        assert a['approval']['payload'] != announce(f, pk)['approval']['payload'] or True
        refused_by_approval(f, pk, 'signature does not verify')

@test
def refuse_signature_by_member_style_leaf_with_its_chain():
    # what enrollment mints: intermediate-signed, serverAuth, DNS SAN. The attacker presents leaf + intermediate.
    with tmp() as t:
        d, pk, f = member(t)
        key, crt = PKI.leaf('member-leaf', '/CN=member1.isle', 'subjectAltName=DNS:member1.isle\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n')
        f.updates_body = forged(f, pk, key, crt.read_text() + PKI.int_crt.read_text())
        refused_by_approval(f, pk, 'exactly one certificate')

@test
def refuse_signature_by_member_style_leaf_alone():
    with tmp() as t:
        d, pk, f = member(t)
        key, crt = PKI.leaf('member-leaf2', '/CN=member1.isle', 'subjectAltName=DNS:member1.isle\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n')
        f.updates_body = forged(f, pk, key, crt)
        refused_by_approval(f, pk, 'does not chain directly to the isle root')

@test
def refuse_approval_lookalike_issued_by_the_intermediate():
    # even CN=isle-release-approval + codeSigning is useless when it is the intermediate that signed it (no -untrusted)
    with tmp() as t:
        d, pk, f = member(t)
        key, crt = PKI.leaf('fake-approval', '/CN=isle-release-approval', APPROVAL_EXT)
        f.updates_body = forged(f, pk, key, crt)
        refused_by_approval(f, pk, 'does not chain directly')

@test
def refuse_approval_leaf_signed_by_another_root():
    with tmp() as t:
        d, pk, f = member(t)
        key, crt = OTHER_PKI.leaf('approval', '/CN=isle-release-approval', APPROVAL_EXT, root=True)
        f.updates_body = forged(f, pk, key, crt)
        refused_by_approval(f, pk, 'does not chain directly')

@test
def refuse_server_auth_leaf_signed_directly_by_the_right_root():
    with tmp() as t:
        d, pk, f = member(t)
        key, crt = PKI.leaf('direct-server', '/CN=isle-release-approval', 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:x.isle\n', root=True)
        f.updates_body = forged(f, pk, key, crt)
        refused_by_approval(f, pk, 'Code Signing only')
    with tmp() as t:     # codeSigning AND serverAuth is also refused
        d, pk, f = member(t)
        key, crt = PKI.leaf('direct-both', '/CN=isle-release-approval', APPROVAL_EXT.replace('codeSigning', 'codeSigning,serverAuth'), root=True)
        f.updates_body = forged(f, pk, key, crt)
        refused_by_approval(f, pk, 'Code Signing only')

@test
def refuse_wrong_subject_even_if_otherwise_perfect():
    with tmp() as t:
        d, pk, f = member(t)
        key, crt = PKI.leaf('wrong-cn', '/CN=someone-else', APPROVAL_EXT, root=True)
        f.updates_body = forged(f, pk, key, crt)
        refused_by_approval(f, pk, 'subject')

@test
def refuse_expired_approval():
    with tmp() as t:
        d, pk, f = member(t); f.updates_body = announce(f, pk)
        f.clock += 31 * 86400
        refused_by_approval(f, pk, 'expired')

@test
def refuse_lower_serial_and_equal_serial_for_another_run():
    with tmp() as t:
        d, pk, f = member(t); key, crt = good_key(f)
        f.runs_dir.mkdir(parents=True)
        (f.runs_dir / 'accepted-serial.json').write_text(json.dumps({'serial': 9000, 'runId': 'a' * 64}))
        f.updates_body = forged(f, pk, key, crt, serial=8999)
        refused_by_approval(f, pk, 'lower than the 9000')
        f2 = Fake(t, 'remote', 'member1'); f2.updates_body = forged(f2, pk, key, crt, serial=9000)
        refused_by_approval(f2, pk, 'different run')
        f3 = Fake(t, 'remote', 'member1'); f3.updates_body = forged(f3, pk, key, crt, serial=9001)    # higher is fine
        assert rr.main(['follow', '--yes'], f3) == 0, f3.said
        assert json.loads((f3.runs_dir / 'accepted-serial.json').read_text())['serial'] == 9001

@test
def equal_serial_same_run_is_accepted_again():
    with tmp() as t:
        d, pk, f = member(t); key, crt = good_key(f)
        f.runs_dir.mkdir(parents=True)
        (f.runs_dir / 'accepted-serial.json').write_text(json.dumps({'serial': 9000, 'runId': pk.run_id}))
        f.updates_body = forged(f, pk, key, crt, serial=9000)
        assert rr.main(['follow', '--yes'], f) == 0, f.said

@test
def refuse_payload_run_id_not_matching_the_record():
    with tmp() as t:
        d, pk, f = member(t); key, crt = good_key(f)
        f.updates_body = forged(f, pk, key, crt, runId='0' * 64)
        refused_by_approval(f, pk, 'is for run 000000000000')

@test
def failed_verification_does_not_record_the_serial():
    with tmp() as t:
        d, pk, f = member(t); a = announce(f, pk); a['approval']['payload'] += ' '; f.updates_body = a
        refused_by_approval(f, pk)
        assert not (f.runs_dir / 'accepted-serial.json').exists()

@test
def store_install_publications_come_from_the_signed_payload():
    # the unsigned notice says one manifest sha, the signed payload another: the step is refused against the signed one
    steps = [{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA}]
    with tmp() as t:
        d = make_packet(t, devices={'member1': steps}); pk = rr.load_packet(d); f = Fake(t, 'remote', 'member1')
        a = announce(f, pk); a['publications'] = [dict(PUBS[0], manifestSha256='9' * 64)]     # unsigned lie that would pass or fail differently
        f.updates_body = a
        assert rr.main(['follow', '--yes'], f) == 0, f.said
    with tmp() as t:
        d = make_packet(t, devices={'member1': steps}); pk = rr.load_packet(d); f = Fake(t, 'remote', 'member1')
        s = signer(f); ap, _ = rr.make_approval(s, pk.run_id, [dict(PUBS[0], manifestSha256='9' * 64)], ['member1'])
        a = announce(f, pk); a['approval'] = ap; f.updates_body = a
        assert rr.main(['follow', '--yes'], f) == 1 and 'announces manifest 999999999999' in refused(f)[0] and 'install' not in f.events, f.said

# ---- device coverage
@test
def member_not_in_signed_devices_does_nothing_even_with_a_star_record():
    with tmp() as t:
        d = make_packet(t, devices={'*': [{'verb': 'update-apply', 'releaseId': RELID}]}); pk = rr.load_packet(d)
        f = Fake(t, 'remote', 'latecomer'); f.updates_body = announce(f, pk)          # signed when latecomer was not in the isle
        assert rr.main(['follow', '--auto'], f) == 0 and not f.said and not f.events and not (f.runs_dir / pk.run_id).exists()
        assert rr.main(['follow', '--yes'], f) == 1 and 'does not cover this device' in refused(f)[0] and not f.events
        f2 = Fake(t, 'remote', 'member2'); f2.updates_body = f.updates_body             # an existing remote is covered
        assert rr.main(['follow', '--yes'], f2) == 0 and f2.events == ['update'], f2.said

@test
def star_resolution_covers_remote_non_mock_devices_core_with_steps_and_waits_on_members_only():
    with tmp() as t:
        d = make_packet(t, devices={'*': [{'verb': 'update-apply', 'releaseId': RELID}]}, publish=False); f = Fake(t)
        f.device_list.append({'name': 'old-core', 'agent_mode': 'core', 'is_mock': False})
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert json.loads(f.notice['run']['approval']['payload'])['devices'] == ['core1', 'member1', 'member2']
        table = [l for l in f.said if l.startswith('  member')]
        assert len(table) == 2 and not any('core1' in l or 'mock1' in l for l in table), f.said
    with tmp() as t:                                       # core with no steps is left out
        d = make_packet(t, devices={'member1': [{'verb': 'update-apply', 'releaseId': RELID}]}, publish=False); f = Fake(t)
        assert rr.main(['run', str(d), '--yes'], f) == 0
        assert json.loads(f.notice['run']['approval']['payload'])['devices'] == ['member1']

@test
def run_refuses_to_approve_a_star_when_the_device_list_is_unreadable():
    with tmp() as t:
        d = make_packet(t, devices={'*': [{'verb': 'update-apply', 'releaseId': RELID}]}); f = Fake(t); f.devices_unreadable = True
        assert rr.main(['run', str(d), '--yes'], f) == 1
        assert 'cannot be resolved' in refused(f)[0] and 'publish' not in f.events and 'update' not in f.events and 'notice' not in f.events

# ---- core minting, serial, resume
@test
def approval_key_verb_mints_keeps_and_renews():
    with tmp() as t:
        f = Fake(t); assert rr.main(['approval-key'], f) == 0, f.said
        text = '\n'.join(f.said)
        assert 'CN=isle-release-approval' in text and 'Test Root main' in text and 'SHA-256' in text and 'PRIVATE' not in text
        ad = f.approval_dir
        assert oct(ad.stat().st_mode & 0o777) == '0o700' and oct((ad / 'key.pem').stat().st_mode & 0o777) == '0o600' and oct((ad / 'cert.pem').stat().st_mode & 0o777) == '0o644'
        info = ossl('x509', '-in', ad / 'cert.pem', '-noout', '-text')
        assert 'ecdsa-with-SHA256' in info and 'CA:FALSE' in info and 'Code Signing' in info and 'DNS:' not in info and 'TLS Web Server' not in info
        before = (ad / 'cert.pem').read_bytes()
        f2 = Fake(t); f2.approval_dir = ad; assert rr.main(['approval-key'], f2) == 0 and (ad / 'cert.pem').read_bytes() == before
        f3 = Fake(t); f3.approval_dir = ad; f3.clock += 720 * 86400          # within 30 days of expiry (730d): re-minted
        rr.ensure_approval_key(f3); assert (ad / 'cert.pem').read_bytes() != before
        f4 = Fake(t, 'remote'); assert rr.main(['approval-key'], f4) == 1 and 'core only' in ' '.join(f4.said)
        f5 = Fake(t); f5.root_user = False; assert rr.main(['approval-key'], f5) == 1
    with tmp() as t:     # a member (no root key) cannot mint
        f = Fake(t); f.ca_dir = Path(t) / 'memberca'; (f.ca_dir).mkdir(); (f.ca_dir / 'isle-root.crt').write_text((PKI.dir / 'isle-root.crt').read_text())
        assert rr.main(['approval-key'], f) == 1 and 'only the core' in refused(f)[0]

@test
def serial_grows_per_new_run_and_a_resumed_run_keeps_its_approval():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.notice_fail_until = 10 ** 6            # announce never lands: run fails after signing
        assert rr.main(['run', str(d), '--yes'], f) == 1
        rid = rr.load_packet(d).run_id
        first = json.loads((f.runs_dir / rid / 'run.json').read_text())['approval']
        serial = json.loads(first['payload'])['serial']; assert json.loads((f.runs_dir / 'serial').read_text()) == serial
        f2 = Fake(t); f2.clock = f.clock + 600
        assert rr.main(['run', str(d), '--yes'], f2) == 0, f2.said
        assert f2.notice['run']['approval'] == first and json.loads((f2.runs_dir / 'serial').read_text()) == serial
        d2 = make_packet(Path(t) / 'two', mutate=lambda doc: doc.update(name='second run')); f3 = Fake(t); f3.clock = f.clock + 900
        assert rr.main(['run', str(d2), '--yes'], f3) == 0, f3.said
        assert json.loads(f3.notice['run']['approval']['payload'])['serial'] > serial

# ---- follow --auto
@test
def auto_is_quiet_when_there_is_nothing_to_do():
    with tmp() as t:
        d, pk, f = member(t)
        assert rr.main(['follow', '--auto'], f) == 0 and not f.said and not f.events         # no run announced
        d, pk, f = member(t, device='stranger'); f.updates_body = announce(f, pk)
        assert rr.main(['follow', '--auto'], f) == 0 and not f.said and not f.events         # run does not name us
        d, pk, f = member(t); f.updates_body = announce(f, pk)
        assert rr.main(['follow', '--auto'], f) == 0 and f.events == ['update'] and f.said[0].startswith('follow: running') and not refused(f)
        f2 = Fake(t, 'remote', 'member1'); f2.updates_body = f.updates_body
        assert rr.main(['follow', '--auto'], f2) == 0 and not f2.said and not f2.events      # already done here
        f3 = Fake(t, 'core'); f3.updates_body = f.updates_body
        assert rr.main(['follow', '--auto'], f3) == 0 and not f3.said                         # not a member

@test
def auto_halts_after_three_failures_and_a_manual_follow_resumes():
    with tmp() as t:
        d, pk, f0 = member(t); body = announce(f0, pk)
        for n in (1, 2, 3):
            f = Fake(t, 'remote', 'member1'); f.updates_body = body; f.update_rcs = [1]; f.status_retryable = False
            assert rr.main(['follow', '--auto'], f) == 1 and refused(f), (n, f.said)
            r = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())
            assert r['autoAttempts'] == n and bool(r.get('halted')) == (n == 3)
        assert r['state'] == 'failed' and r['halted'] is True and r['needs'] == 'sudo isle release follow'
        assert any('HALTED' in l and 'sudo isle release follow' in l for l in f.said)
        f = Fake(t, 'remote', 'member1'); f.updates_body = body
        assert rr.main(['follow', '--auto'], f) == 0 and not f.said and not f.events         # halted: quiet, nothing runs
        f = Fake(t, 'remote', 'member1'); f.updates_body = body; f.status_state = 'succeeded'
        assert rr.main(['status'], f) == 0 and 'HALTED' in ' '.join(f.said)
        f.said.clear(); assert rr.main(['follow', '--yes'], f) == 0, f.said                   # manual resumes
        r = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())
        assert r['state'] == 'done' and 'halted' not in r and 'needs' not in r and r['autoAttempts'] == 0

def auto_follow(t, pk, body, at, **knobs):
    """One firing of the follow timer on member1, `at` seconds after the base time; -> (exit code, world, receipt)."""
    f = Fake(t, 'remote', 'member1'); f.updates_body = body; f.clock = f.t0 = BASE + at
    for k, v in knobs.items(): setattr(f, k, v)
    code = rr.main(['follow', '--auto'], f)
    return code, f, rr.Deps.read_json(f, f.runs_dir / pk.run_id / 'receipt.json')

BASE = time.time() + 7200

@test
def auto_does_not_halt_an_update_that_only_stopped_waiting_for_an_answer():
    with tmp() as t:
        d, pk, f0 = member(t); body = announce(f0, pk); slow = dict(update_rcs=[1, 1], status_stage='provider-engines')
        code, f, r = auto_follow(t, pk, body, 0, **slow)                                   # the update and its one retry both stop there
        assert code == 1 and f.events == ['update', 'retry'] and r['state'] == 'waiting' and r['autoAttempts'] == 0 and 'halted' not in r, (f.said, r)
        assert r['waiting']['tries'] == 1 and r['waiting']['stage'] == 'provider-engines'
        assert any(l.startswith('WAITING:') and 'not halted' in l and 'engine registrations' in l for l in f.said) and not any('HALTED' in l for l in f.said)
        fact = json.loads(rr.report_fact(f.runs_dir))                                       # the core sees a member that is still going
        assert fact['state'] == 'running' and fact['step'].startswith('waiting, tries again on its own: '), fact
        f.said.clear(); assert rr.main(['status'], f) == 0 and 'waiting (not halted' in f.said[0] and 'try 1' in f.said[0], f.said
        code, f, r = auto_follow(t, pk, body, 120, **slow)                                  # the timer fires inside the pause: quiet, nothing runs
        assert code == 0 and not f.said and not f.events and r['waiting']['tries'] == 1
        for n in range(2, 8):                                                               # far more than three tries: never counted, never halted
            code, f, r = auto_follow(t, pk, body, (n - 1) * 400, update_rcs=[1], status_stage='provider-readiness' if n % 2 else 'provider-engines')
            assert code == 1 and f.events == ['retry'] and r['state'] == 'waiting' and r['autoAttempts'] == 0 and 'halted' not in r, (n, f.said)
            assert r['waiting']['tries'] == n and r['waiting']['sinceTime'] == BASE
        code, f, r = auto_follow(t, pk, body, 3000, update_rcs=[0])                         # the answer comes: the same operation finishes
        assert code == 0 and f.events == ['retry'] and r['state'] == 'done' and 'waiting' not in r and 'halted' not in r, f.said
        assert json.loads(rr.report_fact(f.runs_dir))['state'] == 'done'

@test
def auto_halts_a_waiting_update_when_the_limit_has_passed_and_a_manual_follow_resumes():
    with tmp() as t:
        d, pk, f0 = member(t); body = announce(f0, pk); slow = dict(update_rcs=[1, 1], status_stage='provider-engines')
        code, f, r = auto_follow(t, pk, body, 0, **slow); assert r['state'] == 'waiting'
        code, f, r = auto_follow(t, pk, body, rr.WAIT_LIMIT - 60, update_rcs=[1], status_stage='provider-engines'); assert r['state'] == 'waiting' and 'halted' not in r
        code, f, r = auto_follow(t, pk, body, rr.WAIT_LIMIT + 300, update_rcs=[1], status_stage='provider-engines')
        assert code == 1 and r['state'] == 'failed' and r['halted'] is True and r['needs'] == 'sudo isle release follow' and 'waiting' not in r, r
        assert any(l.startswith('HALTED:') and 'trying again for 3 hours' in l and 'sudo isle release follow' in l for l in f.said), f.said
        assert json.loads(rr.report_fact(f.runs_dir))['state'] == 'failed'
        code, f, r = auto_follow(t, pk, body, rr.WAIT_LIMIT + 900, update_rcs=[0]); assert code == 0 and not f.said and not f.events     # halted: quiet
        f = Fake(t, 'remote', 'member1'); f.updates_body = body; f.update_rcs = [0]
        assert rr.main(['follow', '--yes'], f) == 0 and f.events == ['retry'], f.said
        r = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text()); assert r['state'] == 'done' and 'halted' not in r and 'waiting' not in r

@test
def auto_waits_out_a_core_that_is_not_ready_before_the_retry():
    with tmp() as t:
        d, pk, f0 = member(t); body = announce(f0, pk)
        code, f, r = auto_follow(t, pk, body, 0, update_rcs=[1], modules_ok_after=10 ** 9)   # the update fails; the core never becomes ready for the retry
        assert code == 1 and f.events == ['update'] and r['state'] == 'waiting' and r['waiting']['stage'] == 'core-not-ready' and r['autoAttempts'] == 0, (f.said, r)
        assert any(l.startswith('WAITING:') and 'the core' in l for l in f.said)
        code, f, r = auto_follow(t, pk, body, 1000, update_rcs=[0])
        assert code == 0 and f.events == ['retry'] and r['state'] == 'done', f.said

@test
def auto_still_counts_and_halts_on_failures_that_are_not_a_slow_answer():
    with tmp() as t:        # retryable, but stopped where nothing is waited for (the packages): counted, halted after three
        d, pk, f0 = member(t); body = announce(f0, pk)
        for n in (1, 2, 3):
            code, f, r = auto_follow(t, pk, body, n * 400, update_rcs=[1, 1] if n == 1 else [1], status_stage='installing-packages')
            assert code == 1 and r['autoAttempts'] == n and bool(r.get('halted')) == (n == 3) and 'waiting' not in r, (n, f.said, r)
        assert r['state'] == 'failed' and any('HALTED' in l and 'after 3 automatic attempts' in l for l in f.said)
    with tmp() as t:        # a waiting stage but the journal says not retryable: a failure like any other
        d, pk, f0 = member(t); body = announce(f0, pk)
        code, f, r = auto_follow(t, pk, body, 0, update_rcs=[1], status_retryable=False, status_stage='provider-engines')
        assert code == 1 and r['state'] == 'failed' and r['autoAttempts'] == 1 and 'waiting' not in r, r
    with tmp() as t:        # one slow stop, then real failures: the slow stop is forgotten and three real ones halt
        d, pk, f0 = member(t); body = announce(f0, pk)
        code, f, r = auto_follow(t, pk, body, 0, update_rcs=[1, 1], status_stage='provider-engines'); assert r['state'] == 'waiting'
        for n in (1, 2, 3):
            code, f, r = auto_follow(t, pk, body, n * 400, update_rcs=[1], status_stage='installing-packages')
            assert r['autoAttempts'] == n and 'waiting' not in r and bool(r.get('halted')) == (n == 3), (n, r)
    with tmp() as t:        # a hand-typed follow never waits: it says the refusal and leaves the run failed, as before
        d, pk, f0 = member(t); body = announce(f0, pk)
        f = Fake(t, 'remote', 'member1'); f.updates_body = body; f.update_rcs = [1, 1]; f.status_stage = 'provider-engines'
        assert rr.main(['follow', '--yes'], f) == 1 and refused(f) and not any(l.startswith('WAITING') for l in f.said)
        r = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text()); assert r['state'] == 'failed' and 'waiting' not in r and 'halted' not in r

@test
def auto_verification_refusal_is_said_once_and_leaves_no_receipt():
    with tmp() as t:
        d, pk, f = member(t); a = announce(f, pk); del a['approval']; body = a
        f.updates_body = body
        assert rr.main(['follow', '--auto'], f) == 1 and 'no signed approval' in refused(f)[0]
        for _ in range(2):
            f = Fake(t, 'remote', 'member1'); f.updates_body = body
            assert rr.main(['follow', '--auto'], f) == 0 and not f.said and not f.events
        assert not (f.runs_dir / pk.run_id).exists() and not f.reports
        a2 = announce(f, pk); a2['approval']['payload'] += ' '; f = Fake(t, 'remote', 'member1'); f.updates_body = a2     # a different reason speaks again
        assert rr.main(['follow', '--auto'], f) == 1 and 'signature' in refused(f)[0]
        good = announce(f, pk); f = Fake(t, 'remote', 'member1'); f.updates_body = good
        assert rr.main(['follow', '--auto'], f) == 0 and f.events == ['update']

@test
def one_flock_for_manual_and_auto_follow():
    with tmp() as t:
        d, pk, f = member(t); f.updates_body = announce(f, pk)
        held = rr.Deps().try_lock(f.runs_dir / 'follow.lock'); assert held
        assert rr.main(['follow', '--auto'], f) == 0 and not f.said and not f.events
        assert rr.main(['follow', '--yes'], f) == 1 and 'another release follow is already running' in refused(f)[0] and not f.events
        held.close()
        f.said.clear(); assert rr.main(['follow', '--auto'], f) == 0 and f.events == ['update']

# ---- core wait
def run_with_members(t, state, extra=None, args=('--yes',)):
    d = make_packet(t); f = Fake(t); f.member_state = {'member1': state}
    if extra: extra(f)
    return rr.main(['run', str(d)] + list(args), f), f

@test
def wait_exit_0_when_all_done_and_prints_changes():
    with tmp() as t:
        code, f = run_with_members(t, lambda age: 'running' if age < 60 else 'done')
        assert code == 0, f.said
        lines = [l for l in f.said if l.startswith('member1:')]
        assert lines[0].startswith('member1: running') and lines[-1].startswith('member1: done') and len(lines) == 2
        assert any('Member results' in l for l in f.said)

@test
def wait_exit_1_when_a_member_failed():
    with tmp() as t:
        code, f = run_with_members(t, 'failed')
        assert code == 1 and any('Failed: member1' in l for l in f.said)

@test
def wait_exit_3_when_still_pending_and_names_them():
    with tmp() as t:
        code, f = run_with_members(t, None, args=('--yes', '--wait', '1'))
        text = ' '.join(f.said)
        assert code == 3 and 'pending when the wait ended: member1' in text and 'catch up on their timers' in text
        assert f.clock - f.t0 < 200                      # honoured the 1-minute limit
    with tmp() as t:                                     # a fact for a DIFFERENT run counts as pending
        code, f = run_with_members(t, 'done', extra=lambda f: setattr(f, 'fact_run', 'f' * 64), args=('--yes', '--wait', '1'))
        assert code == 3
    with tmp() as t:                                     # an unreadable device list never counts as done
        code, f = run_with_members(t, 'done', extra=lambda f: setattr(f, 'devices_unreadable', True), args=('--yes', '--wait', '1'))
        assert code == 3

@test
def no_wait_does_not_read_the_device_list_and_options_validate():
    with tmp() as t:
        code, f = run_with_members(t, None, args=('--yes', '--no-wait'))
        assert code == 0 and not any(u.endswith('/api/islemesh/devices') for u, _ in f.http_log)
        d = make_packet(t); f = Fake(t)
        assert rr.main(['run', str(d), '--wait', '5', '--no-wait'], f) == 2 and not f.argv
        assert rr.main(['run', str(d), '--wait', 'x'], f) == 2 and rr.main(['run', str(d), '--bogus'], f) == 2 and not f.argv

@test
def advisory_reports_never_make_a_member_skip_or_execute():
    # a member that "reports done" on the open channel still runs its own steps from the signed approval
    with tmp() as t:
        d, pk, f = member(t); f.updates_body = announce(f, pk); f.member_state = {'member1': 'done'}
        assert rr.main(['follow', '--yes'], f) == 0 and f.events == ['update']
        assert not any(u.endswith('/api/islemesh/devices') for u, _ in f.http_log)
    src = Path(rr.__file__).read_text(); assert 'ADVISORY ONLY' in src

@test
def status_on_the_core_shows_the_member_table():
    with tmp() as t:
        code, f = run_with_members(t, 'done'); f.said.clear()
        assert rr.main(['status'], f) == 0
        assert any(l.startswith('  member1') and 'done' in l for l in f.said) and 'Member reports' in ' '.join(f.said)

# ---- --expect
@test
def expect_must_match_the_packet_run_id():
    with tmp() as t:
        d = make_packet(t); rid = rr.load_packet(d).run_id
        f = Fake(t); assert rr.main(['check', str(d), '--expect', rid], f) == 0
        f = Fake(t); assert rr.main(['check', str(d), '--expect', '0' * 64], f) == 1 and 'expected run id' in refused(f)[0]
        f = Fake(t); assert rr.main(['run', str(d), '--yes', '--expect', '0' * 64], f) == 1 and not f.argv and 'expected run id' in refused(f)[0]
        f = Fake(t); assert rr.main(['run', str(d), '--yes', '--no-wait', '--expect', rid], f) == 0, f.said
        f = Fake(t); assert rr.main(['check', str(d), '--expect', 'abc'], f) == 2

# ---- report_fact
@test
def report_fact_none_running_failed_corrupt():
    with tmp() as t:
        rd = Path(t) / 'runs'
        assert rr.report_fact(str(rd)) is None                         # no directory
        rd.mkdir(); assert rr.report_fact(rd) is None                  # no receipt
        (rd / ('a' * 64)).mkdir(); (rd / ('a' * 64) / 'receipt.json').write_text('{not json')
        assert rr.report_fact(str(rd)) is None                         # corrupt
        run = rd / ('b' * 64); run.mkdir()
        (run / 'receipt.json').write_text(json.dumps({'runId': 'b' * 64, 'serial': 7, 'state': 'running', 'updatedAt': 'U1', 'steps': [
            {'state': 'done', 'summary': 'one', 'detail': ''}, {'state': 'running', 'summary': 'two ' + 'x' * 400, 'detail': ''}]}))
        out = rr.report_fact(str(rd)); assert isinstance(out, str)
        v = json.loads(out); assert v['runId'] == 'b' * 64 and v['serial'] == 7 and v['state'] == 'running' and v['updatedAt'] == 'U1' and len(v['step']) <= 200 and v['step'].startswith('two')
        run2 = rd / ('c' * 64); run2.mkdir()
        (run2 / 'receipt.json').write_text(json.dumps({'runId': 'c' * 64, 'state': 'refused', 'steps': [{'state': 'failed', 'summary': 'install x', 'detail': 'boom'}]}))
        os.utime(run2 / 'receipt.json', (time.time() + 100, time.time() + 100))
        v = json.loads(rr.report_fact(str(rd))); assert v['runId'] == 'c' * 64 and v['state'] == 'failed' and v['step'] == 'install x: boom' and v['serial'] is None
        assert set(v) == {'runId', 'serial', 'state', 'step', 'updatedAt'}
        assert rr.report_fact(None) is None                            # never raises

@test
def report_fact_reflects_a_real_follow_and_the_import_is_free_of_side_effects():
    with tmp() as t:
        d, pk, f = member(t); f.updates_body = announce(f, pk)
        assert rr.main(['follow', '--yes'], f) == 0
        v = json.loads(rr.report_fact(str(f.runs_dir)))
        assert v['runId'] == pk.run_id and v['state'] == 'done' and type(v['serial']) is int
    # importing (capabilities.py does it every 2 minutes) prints nothing, writes nothing, runs no command
    here = tempfile.mkdtemp()
    p = subprocess.run([sys.executable, '-I', '-c', 'import sys; sys.path.insert(0, %r); import release_run; print(callable(release_run.report_fact))' % str(Path(rr.__file__).parent)],
                       capture_output=True, text=True, cwd=here)
    assert p.returncode == 0 and p.stdout == 'True\n' and p.stderr == '' and os.listdir(here) == [], (p.stdout, p.stderr)


# ---- slice 2b: whole releases in one packet
def check_refusal(t, needle, **kw):
    d = full_packet(t, **kw) if not kw.pop('plain', False) else make_packet(t, **kw); f = Fake(t)
    code = rr.main(['check', str(d)], f)
    assert code == 1 and needle in ' '.join(f.said), (needle, f.said)

@test
def an_app_new_in_the_release_is_waited_for_after_the_core_updated():
    """Release 105: the core's backend learns a new store app from the release itself, so the core updates first."""
    def order(doc): doc['devices']['core1'] = [{'verb': 'backup'}, {'verb': 'update-apply', 'releaseId': 'published'},
                                               {'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA}]
    with tmp() as t:
        d = full_packet(t, mutate=order); f = Fake(t); f.catalog_needs_update = True
        assert rr.main(['run', str(d)], f) == 0, f.said
        rid = f.notice['run']['runId']; receipt = json.loads((f.runs_dir / rid / 'receipt.json').read_text())
        keys = [s['key'] for s in receipt['steps']]
        assert keys.index('step:1:update-apply') < keys.index('wait-served:' + APP) < keys.index('step:2:store-install'), keys
        assert len([k for k in keys if k.startswith('step:')]) == 3 and receipt['state'] == 'done', keys
    with tmp() as t:        # the install listed first (an app the core already knows): nothing is moved
        d = full_packet(t); f = Fake(t)
        assert rr.main(['run', str(d)], f) == 0, f.said
        rid = f.notice['run']['runId']; keys = [s['key'] for s in json.loads((f.runs_dir / rid / 'receipt.json').read_text())['steps']]
        assert keys.index('wait-served:' + APP) < keys.index('step:0:store-install') < keys.index('step:1:update-apply'), keys
    assert rr.leading_update([{'verb': 'backup'}, {'verb': 'store-install'}]) == 0      # a backup alone moves nothing

@test
def full_packet_checks_and_summary_says_the_id_is_assigned_at_publication():
    with tmp() as t:
        d = full_packet(t); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 0, f.said
        text = '\n'.join(f.said)
        assert text.index('runtime images from') < text.index('package file(s) from') < text.index('catalog release')     # fixed order, not packet order
        assert 'release id does not exist yet' in text and 'assigned at publication' in text and 'core1' in text
        pk = rr.load_packet(d)
        assert [p['kind'] for p in pk.publications] == ['runtime', 'debs', 'catalog']
        assert 'runtime/images/backend.tar' in pk.files and 'debs/isle-mesh-cli_1.deb' in pk.files and 'runtime/manifest.json' in pk.files

@test
def packet_refuses_an_unlisted_deb_and_odd_files_in_the_debs_dir():
    with tmp() as t: check_refusal(t, 'not listed in SHA256SUMS', sums_skip=('debs/isle-app-store_1.deb',))
    with tmp() as t:
        def extra(doc): (Path(t) / 'packet' / 'debs').mkdir(exist_ok=True); (Path(t) / 'packet' / 'debs' / 'README').write_text('x')
        check_refusal(t, 'is not a .deb', mutate=lambda doc: extra(doc))
    with tmp() as t:
        def link(doc):
            (Path(t) / 'packet' / 'debs').mkdir(exist_ok=True); os.symlink('isle-mesh-cli_1.deb', Path(t) / 'packet' / 'debs' / 'alias.deb')
        check_refusal(t, 'not a regular file', mutate=link)
    with tmp() as t:
        def sub(doc): (Path(t) / 'packet' / 'debs' / 'nested').mkdir(parents=True, exist_ok=True)
        check_refusal(t, 'not a regular file', mutate=sub)
    with tmp() as t:        # a listed file whose bytes changed after SHA256SUMS was made
        d = full_packet(t); (d / 'debs' / 'isle-mesh-cli_1.deb').write_bytes(b'changed'); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'checksum mismatch' in ' '.join(f.said)

@test
def packet_refuses_missing_or_unlisted_runtime_archives_and_bad_manifests():
    with tmp() as t: check_refusal(t, 'not listed in SHA256SUMS', sums_skip=('runtime/images/backend.tar',))
    with tmp() as t:
        d = full_packet(t); (d / 'runtime' / 'images' / 'backend.tar').unlink(); write_sums(d); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'not there' in ' '.join(f.said)
    with tmp() as t:
        d = full_packet(t); m = runtime_doc(); m['runtimes']['core'][0]['image']['archive']['source'] = '/etc/passwd'
        (d / 'runtime' / 'manifest.json').write_text(json.dumps(m)); write_sums(d); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'relative to the manifest' in ' '.join(f.said)
    with tmp() as t:
        d = full_packet(t); m = runtime_doc(); m['runtimes']['core'][0]['image']['archive']['source'] = '../../outside.tar'
        (d / 'runtime' / 'manifest.json').write_text(json.dumps(m)); write_sums(d); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'leaves the packet' in ' '.join(f.said)
    with tmp() as t:
        d = full_packet(t); (d / 'runtime' / 'manifest.json').write_text(json.dumps({'runtimes': {'core': 'x'}})); write_sums(d); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'must be a list' in ' '.join(f.said)

@test
def packet_refuses_two_entries_runtime_without_debs_and_unbound_published():
    with tmp() as t: check_refusal(t, 'at most one runtime, one debs and one dependencies', mutate=lambda doc: doc['publish'].append({'kind': 'debs', 'dir': 'debs'}))
    with tmp() as t: check_refusal(t, 'at most one runtime, one debs and one dependencies', mutate=lambda doc: doc['publish'].append({'kind': 'runtime', 'manifest': 'runtime/manifest.json'}))
    with tmp() as t:
        check_refusal(t, 'needs the debs entry too', mutate=lambda doc: doc.update(publish=[p for p in doc['publish'] if p['kind'] != 'debs']))
    with tmp() as t:        # "published" with no runtime/debs publication at all, and with only a catalog one
        steps = [{'verb': 'update-apply', 'releaseId': 'published'}]
        for pub in (False, True):
            d = make_packet(Path(t) / str(pub), devices={'member1': steps}, publish=pub); f = Fake(t)
            assert rr.main(['check', str(d)], f) == 1 and '"published" needs a runtime or debs publication' in ' '.join(f.said), f.said
    with tmp() as t:        # debs alone is fine and makes "published" legal
        d = Path(t) / 'packet'
        make_packet(t, devices={'member1': [{'verb': 'update-apply', 'releaseId': 'published'}]}, publish=False, mutate=lambda doc: add_debs(doc, d))
        assert rr.main(['check', str(d)], Fake(t)) == 0

PACKET_CORE_ORDER = ['confirm', 'publish-runtime', 'publish-debs', 'publish', 'install', 'update', 'notice']

KEPT_SHA = 'e' * 64
def kept_doc(**change):
    """The agent's image comes with the packet; the backend's is kept as the core publishes it (no archive)."""
    m = runtime_doc()
    archive = dict({'url': 'https://apt.isle/runtime/%s.tar' % KEPT_SHA, 'sha256': KEPT_SHA, 'size': 77}, **change)
    for mode in ('core', 'remote'): m['runtimes'][mode][0]['image']['archive'] = dict(archive)
    return m

def kept_packet(t, manifest=None):
    d = full_packet(t); (d / 'runtime' / 'manifest.json').write_text(json.dumps(manifest or kept_doc())); write_sums(d)
    return d

@test
def a_runtime_row_without_an_archive_names_the_published_file_and_the_summary_says_so():
    with tmp() as t:
        d = kept_packet(t); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 0, f.said
        pub = rr.load_packet(d).publications[0]
        assert pub['archives'] == ['runtime/images/backend.tar']
        assert pub['kept'] == [{'mode': m, 'container': 'prf-isle-backend', 'sha256': KEPT_SHA, 'size': 77} for m in ('core', 'remote')]
        text = '\n'.join(f.said)
        assert 'carries no archive for: core prf-isle-backend, remote prf-isle-backend' in text and 'core must still have their files' in text
    for change in ({'url': 'https://apt.isle/runtime/other.tar'}, {'url': 'https://elsewhere.isle/runtime/%s.tar' % KEPT_SHA},
                   {'size': 0}, {'sha256': 'E' * 64}, {'note': 'one key more'}):
        with tmp() as t:
            d = kept_packet(t, kept_doc(**change)); f = Fake(t)
            assert rr.main(['check', str(d)], f) == 1 and 'has to name the file the core publishes' in ' '.join(f.said), (change, f.said)
    with tmp() as t:        # every row kept: the packet changes no runtime image, so it has no business publishing one
        m = kept_doc(); m['runtimes']['remote'][1]['image']['archive'] = dict(m['runtimes']['core'][0]['image']['archive'])
        d = kept_packet(t, m); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'names no runtime image the packet carries' in ' '.join(f.said), f.said

@test
def the_core_refuses_a_kept_runtime_image_it_does_not_publish_before_anything_is_published():
    for size in (None, 76):                      # no such file, and a file of another size
        with tmp() as t:
            d = kept_packet(t); f = Fake(t); f.update_rcs = [0]
            f.published_runtime_size = lambda sha, size=size: size
            assert rr.main(['run', str(d), '--yes'], f) == 1, f.said
            text = ' '.join(f.said)
            assert 'REFUSED: publish-runtime on core1' in text and 'prf-isle-backend (%s.tar)' % KEPT_SHA[:12] in text, f.said
            assert 'Nothing was published' in text and '--all-images' in text
            assert f.events == [] and not [a for a in f.argv if a[:1] == ['bash']], (f.events, f.argv)
            assert f.notice == {'id': 'x' * 64, 'packages': [1], 'command': 'keep me'}
    with tmp() as t:                             # the core has the file: the run goes on as any other
        d = kept_packet(t); f = Fake(t); f.update_rcs = [0]; asked = []
        f.published_runtime_size = lambda sha: asked.append(sha) or 77
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert set(asked) == {KEPT_SHA} and f.events == [e for e in PACKET_CORE_ORDER if e != 'confirm'], (asked, f.events)


@test
def full_run_executes_in_fixed_order_from_a_copy_and_signs_the_release_id():
    with tmp() as t:
        d = full_packet(t); f = Fake(t); f.update_rcs = [0]
        seen = {}
        def hook(kind):
            seen[kind] = (f.runs_dir / rr.load_packet(d).run_id / 'packet')
            seen[kind + '-mode'] = oct(seen[kind].stat().st_mode & 0o777)
        f.on_publish = hook
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert f.events == [e for e in PACKET_CORE_ORDER if e != 'confirm'], f.events
        pk = rr.load_packet(d); copy = f.runs_dir / pk.run_id / 'packet'
        argvs = [a for a in f.argv if a[:1] == ['bash']]
        assert argvs == [['bash', str(f.scripts / 'update.sh'), 'publish-runtime', str(copy / 'runtime/manifest.json')],
                         ['bash', str(f.scripts / 'apt-repo.sh'), 'publish', '--from', str(copy / 'debs')],
                         ['bash', str(f.scripts / 'store.sh'), 'publish', str(copy / 'release.json')]], argvs
        assert seen['debs-mode'] == '0o700' and not copy.exists()                       # copy removed when the core's part finished
        rid = 'ab' * 32
        assert ['python3', str(f.scripts / 'operations.py'), 'run', 'update', 'apply', rid] in f.argv
        receipt = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())
        assert [s['verb'] for s in receipt['steps']] == ['publish-runtime', 'publish-debs', 'release-id', 'wait-served', 'publish', 'wait-served', 'store-install', 'update-apply', 'announce']
        assert next(s for s in receipt['steps'] if s['verb'] == 'release-id')['data'] == {'releaseId': rid}
        assert json.loads(f.notice['run']['approval']['payload'])['releaseId'] == rid
        assert any('Release id assigned by publication: ' + rid in l for l in f.said)

@test
def member_resolves_published_only_from_the_signed_payload():
    with tmp() as t:
        d = full_packet(t); f = Fake(t); f.update_rcs = [0]
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        body = copy.deepcopy(f.notice['run']); body['releaseId'] = 'f' * 64          # an unsigned field that disagrees: ignored
        m = Fake(t, 'remote', 'member1'); m.runs_dir = Path(t) / 'mruns'; m.updates_body = body
        assert rr.main(['follow', '--yes'], m) == 0, m.said
        assert ['python3', str(m.scripts / 'operations.py'), 'run', 'update', 'apply', 'ab' * 32] in m.argv
        assert not any('f' * 64 in a for a in m.argv)
    with tmp() as t:        # null or malformed releaseId in the signed payload: refused before anything runs
        d = full_packet(t); pk = rr.load_packet(d)
        for bad in (None, 'zz', 'A' * 64, 'f' * 63):
            f = Fake(t, 'remote', 'member1'); key, crt = good_key(f)
            f.updates_body = forged(f, pk, key, crt, releaseId=bad, publications=[])
            f.updates_body['record'] = pk.record; f.updates_body['devices'] = pk.doc['devices']
            code = rr.main(['follow', '--yes'], f)
            assert code == 1 and 'no valid release id' in refused(f)[0] and not f.events and not (f.runs_dir / pk.run_id).exists(), (bad, f.said)
        f = Fake(t, 'remote', 'member1'); key, crt = good_key(f); f.updates_body = forged(f, pk, key, crt, releaseId=None, publications=[])
        f.updates_body['releaseId'] = 'f' * 64                                           # unsigned id must not rescue it
        assert rr.main(['follow', '--auto'], f) == 1 and not f.events

@test
def wait_served_for_the_release_checks_id_packages_and_runtime_assets():
    with tmp() as t:        # /updates still names the old id for 100 s, then everything appears
        d = full_packet(t); f = Fake(t); f.update_rcs = [0]; f.release_after = 100; f.assets_after = 160
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        waits = [l for l in f.said if l.startswith('wait-served release') and 'still missing' in l]
        assert waits and 'names release old' in waits[0] and any('answers 404' in w for w in waits), waits
        urls = [u for u, head in f.http_log if head and u.startswith('https://apt.isle/')]
        assert 'https://apt.isle/isle-mesh-cli_1.deb' in urls and RT_URL in urls
    with tmp() as t:        # a runtime asset never appears: refused, nothing installed or announced
        d = full_packet(t); f = Fake(t); f.missing_urls = {RT_URL}
        assert rr.main(['run', str(d), '--yes'], f) == 1
        assert 'wait-served release' in refused(f)[0] and RT_URL in refused(f)[0] and not {'install', 'update', 'notice', 'publish'} & set(f.events)
        assert (f.runs_dir / rr.load_packet(d).run_id / 'packet').is_dir()               # failure keeps the copy

@test
def release_id_refuses_a_notice_that_this_publication_did_not_rebuild():
    with tmp() as t:        # apt-repo.sh only WARNS when the notice cannot be written; the run must not continue on a stale id
        d = full_packet(t); f = Fake(t); f.notice_stale = True; f.notice = {'id': 'c' * 64, 'publishedAt': datetime.fromtimestamp(f.clock - 3600, timezone.utc).isoformat(), 'packages': [{'file': 'x.deb'}]}
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'release-id' in refused(f)[0] and 'not rebuilt' in refused(f)[0] and not {'install', 'update', 'notice'} & set(f.events)

@test
def publication_failure_resumes_where_it_stopped_and_reuses_the_copy():
    with tmp() as t:
        d = full_packet(t); f = Fake(t); f.apt_rc = 1
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'publish-debs' in refused(f)[0]
        assert f.events == ['publish-runtime', 'publish-debs'], f.events
        pk = rr.load_packet(d); copy = f.runs_dir / pk.run_id / 'packet'
        ino = (copy / 'debs' / 'isle-mesh-cli_1.deb').stat().st_ino
        f2 = Fake(t); f2.update_rcs = [0]; f2.runtime_published = f.runtime_published
        assert rr.main(['run', str(d), '--yes'], f2) == 0, f2.said
        assert f2.events == ['publish-debs', 'publish', 'install', 'update', 'notice'], f2.events     # runtime was not published again
        assert f2.publish_argv[0][4] == str(copy / 'debs') and not copy.exists()
        # a finished run re-run: nothing is published and no copy is made at all
        f3 = Fake(t); f3.notice = f2.notice; assert rr.main(['run', str(d), '--yes'], f3) == 0
        assert not {'publish-runtime', 'publish-debs', 'publish', 'install', 'update'} & set(f3.events) and not (f.runs_dir / pk.run_id / 'packet').exists()
    with tmp() as t:        # a runtime publication that fails stops before any package is published
        d = full_packet(t); f = Fake(t); f.runtime_rc = 1
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'publish-debs' not in f.events

# ---- a dependency set in a packet
def deps_packet(t, **kw):
    """The full packet plus a dependency set, the set listed last on purpose."""
    more, own = kw.pop('mutate', None), {k: kw.pop(k) for k in ('system', 'entry') if k in kw}
    def mutate(doc):
        add_deps(doc, Path(t) / 'packet', **own)
        if more: more(doc)
    return full_packet(t, mutate=mutate, **kw)

DEPS_ORDER = ['publish-dependencies', 'publish-runtime', 'publish-debs', 'publish', 'install', 'update', 'notice']

@test
def a_dependency_set_checks_and_the_record_holds_one_line_for_its_folder():
    with tmp() as t:
        d = deps_packet(t); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 0, f.said
        text = '\n'.join(f.said)
        assert 'the dependency set of ubuntu-22.04: 2 package file(s) from %s, served under deps/jammy' % DEPS_DIR in text
        assert text.index('the dependency set of') < text.index('runtime images from') < text.index('package file(s) from debs')
        pk = rr.load_packet(d)
        assert [p['kind'] for p in pk.publications] == ['dependencies', 'runtime', 'debs', 'catalog']
        assert [k for k in pk.files if k.startswith('dependencies')] == [DEPS_DIR + '/']               # one line, not one per file
        listed = len((d / 'SHA256SUMS').read_text().splitlines())
        assert pk.checked == listed == len(pk.files) + 3 and 'Packet is valid: %d file(s) match SHA256SUMS' % listed in text
        assert pk.publications[0] == {'kind': 'dependencies', 'dir': DEPS_DIR, 'system': 'ubuntu-22.04', 'release': 'jammy',
                                      'files': {n: rr.sha256_bytes(b) for n, b in DEPS.items()}}
        assert rr.record_problem(pk.record) is None                                                    # a member reads the same record
        ids = {pk.run_id}
        for name, data in (('libfoo_1_amd64.deb', b'other'), ('CLOSURE_URIS.txt', b'other'), ('ubuntu-22.04.txt', b'other')):
            (d / DEPS_DIR / name).write_bytes(data); write_sums(d); ids.add(rr.load_packet(d).run_id)   # every byte of the folder is in the run id
        assert len(ids) == 4
        (d / DEPS_DIR / 'libfoo_1_amd64.deb').rename(d / DEPS_DIR / 'libfoo_2_amd64.deb'); write_sums(d)
        assert rr.load_packet(d).run_id not in ids                                                      # and so is every name

@test
def a_dependency_set_is_refused_when_it_does_not_say_one_known_system_or_holds_an_unlisted_file():
    marker = DEPS_DIR + '/ubuntu-22.04.txt'
    with tmp() as t:
        d = deps_packet(t, mutate=lambda doc: doc['publish'].append({'kind': 'dependencies', 'dir': DEPS_DIR})); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'at most one runtime, one debs and one dependencies entry' in ' '.join(f.said)
    for system, words in (([], 'with one file <system id>.txt (it has: none)'),
                          (['ubuntu-22.04', 'ubuntu-24.04'], '(it has: ubuntu-22.04.txt, ubuntu-24.04.txt)'),
                          ('ubuntu-18.04', 'is built for a system this CLI does not know')):
        with tmp() as t:
            d = deps_packet(t, system=system); f = Fake(t)
            assert rr.main(['check', str(d)], f) == 1 and words in ' '.join(f.said), (system, f.said)
    with tmp() as t:        # the file that names the system is not listed: the copy the core publishes from would not hold it
        d = deps_packet(t, sums_skip=(marker,)); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'not listed in SHA256SUMS' in ' '.join(f.said) and marker in ' '.join(f.said), f.said
    with tmp() as t:
        d = deps_packet(t, sums_skip=(DEPS_DIR + '/CLOSURE_URIS.txt',)); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'not listed in SHA256SUMS' in ' '.join(f.said)
    for label, spoil, words in (
            ('link', lambda d: os.symlink('libfoo_1_amd64.deb', d / DEPS_DIR / 'alias.deb'), 'not a regular file'),
            ('folder', lambda d: (d / DEPS_DIR / 'nested').mkdir(), 'not a regular file'),
            ('changed', lambda d: (d / DEPS_DIR / 'libfoo_1_amd64.deb').write_bytes(b'changed'), 'checksum mismatch'),
            ('gone', lambda d: (d / DEPS_DIR / 'ubuntu-22.04.txt').unlink(), 'it has: none')):
        with tmp() as t:
            d = deps_packet(t); spoil(d); f = Fake(t)
            assert rr.main(['check', str(d)], f) == 1 and words in ' '.join(f.said), (label, f.said)
    with tmp() as t:
        d = deps_packet(t)
        for n in DEPS: (d / DEPS_DIR / n).unlink()
        write_sums(d); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and 'no .deb files in ' + DEPS_DIR in ' '.join(f.said), f.said
    with tmp() as t: check_refusal(t, 'leaves the packet', mutate=lambda doc: doc['publish'].append({'kind': 'dependencies', 'dir': '../elsewhere'}))
    with tmp() as t: check_refusal(t, 'not a directory inside the packet', mutate=lambda doc: doc['publish'].append({'kind': 'dependencies', 'dir': 'absent'}))
    with tmp() as t: check_refusal(t, 'unknown key', mutate=lambda doc: doc['publish'].append({'kind': 'dependencies', 'dir': 'debs', 'release': 'jammy'}))

@test
def a_dependency_set_is_published_first_and_alone_and_waited_for():
    with tmp() as t:
        d = deps_packet(t); f = Fake(t); f.update_rcs = [0]; f.deps_after = 40
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert f.events == DEPS_ORDER, f.events
        pk = rr.load_packet(d); copy = f.runs_dir / pk.run_id / 'packet'
        assert f.publish_argv[0] == ['bash', str(f.scripts / 'apt-repo.sh'), 'publish', '--only-dependencies', '--dependencies-from', str(copy / DEPS_DIR)]
        assert f.deps_others == ['CLOSURE_URIS.txt', 'ubuntu-22.04.txt']                 # the copy held the file that names the system
        assert f.deps_published == pk.publications[0]['files'] and not copy.exists()
        receipt = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())
        assert [s['verb'] for s in receipt['steps']][:4] == ['publish-dependencies', 'wait-served', 'publish-runtime', 'publish-debs'], receipt['steps']
        waits = [l for l in f.said if l.startswith('wait-served dependencies') and 'still missing' in l]
        assert waits and 'https://apt.isle/deps/jammy/Packages answers 404' in waits[0], f.said
        heads = [u for u, head in f.http_log if head]
        assert 'https://apt.isle/libfoo_1_amd64.deb' in heads and 'https://apt.isle/libbar_2%253a1_all.deb' in heads, heads
        first_runtime = next(i for i, a in enumerate(f.argv) if a[:1] == ['bash'] and a[2] == 'publish-runtime')
        index_read = max(i for i, (u, head) in enumerate(f.http_log) if u.endswith('/deps/jammy/Packages'))
        assert f.http_log.index(('https://apt.isle/libfoo_1_amd64.deb', True)) > index_read
        assert f.argv.index(f.publish_argv[0]) < first_runtime
        assert json.loads(f.notice['run']['approval']['payload'])['releaseId'] == 'ab' * 32           # the release id is the packages' one, as before

@test
def a_dependency_set_that_is_not_served_stops_the_run_before_anything_else_is_published():
    cases = (('unlisted', lambda f: setattr(f, 'deps_unlisted', {'libfoo_1_amd64.deb'}), 'lists 1 of the 2 package files of the set with their checksums (first one it does not: libfoo_1_amd64.deb)'),
             ('other bytes', lambda f: setattr(f, 'deps_wrong', {'libbar_2%3a1_all.deb': 'e' * 64}), 'first one it does not: libbar_2%3a1_all.deb'),
             ('no index', lambda f: setattr(f, 'deps_after', 10 ** 9), 'https://apt.isle/deps/jammy/Packages answers 404'),
             ('no file', lambda f: setattr(f, 'missing_urls', {'https://apt.isle/libbar_2%253a1_all.deb'}), 'https://apt.isle/libbar_2%3a1_all.deb answers 404'))
    for label, spoil, words in cases:
        with tmp() as t:
            d = deps_packet(t); f = Fake(t); spoil(f)
            assert rr.main(['run', str(d), '--yes'], f) == 1, (label, f.said)
            assert 'wait-served dependencies' in refused(f)[0] and words in refused(f)[0], (label, refused(f))
            assert f.events == ['publish-dependencies'], (label, f.events)
            assert (f.runs_dir / rr.load_packet(d).run_id / 'packet').is_dir()               # failure keeps the copy
            if label == 'unlisted': assert not [u for u, head in f.http_log if head and u.endswith('.deb')]   # no file is asked for before the index lists them all

@test
def a_dependency_set_publication_resumes_where_it_stopped():
    with tmp() as t:        # the set itself failed: nothing else ran, and the second run starts with it
        d = deps_packet(t); f = Fake(t); f.deps_rc = 1
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'publish-dependencies' in refused(f)[0] and f.events == ['publish-dependencies'], f.said
        f2 = Fake(t); f2.update_rcs = [0]
        assert rr.main(['run', str(d), '--yes'], f2) == 0 and f2.events == DEPS_ORDER, f2.events
    with tmp() as t:        # the packages failed after the set was served: the set is not published a second time
        d = deps_packet(t); f = Fake(t); f.apt_rc = 1
        assert rr.main(['run', str(d), '--yes'], f) == 1 and f.events == DEPS_ORDER[:3], f.events
        f2 = Fake(t); f2.update_rcs = [0]; f2.runtime_published = f.runtime_published; f2.deps_published = f.deps_published
        assert rr.main(['run', str(d), '--yes'], f2) == 0 and f2.events == DEPS_ORDER[2:], f2.events
        assert not [u for u, head in f2.http_log if '/deps/' in u]

@test
def a_packet_may_hold_a_dependency_set_and_nothing_else_to_publish():
    with tmp() as t:
        d = make_packet(t, devices={'core1': []}, verify=[], publish=False, mutate=lambda doc: add_deps(doc, Path(t) / 'packet')); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 0, f.said
        before = copy.deepcopy(f.notice)
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert f.events == ['publish-dependencies', 'notice'], f.events
        assert f.notice['id'] == before['id'] and f.notice['packages'] == before['packages']           # the release the core announces is the one it was
        assert not [a for a in f.argv if a[:1] == ['bash'] and a[2:4] == ['publish', '--from']]
    with tmp() as t:        # "published" names the release id of packages; a set has none
        d = make_packet(t, devices={'member1': [{'verb': 'update-apply', 'releaseId': 'published'}]}, publish=False, mutate=lambda doc: add_deps(doc, Path(t) / 'packet')); f = Fake(t)
        assert rr.main(['check', str(d)], f) == 1 and '"published" needs a runtime or debs publication' in ' '.join(f.said), f.said

@test
def a_set_alone_is_checked_by_the_devices_a_check_names_though_they_have_no_step():
    served = 'https://apt.isle/deps/jammy/InRelease'
    def packet(t, verify):
        return make_packet(t, devices={'core1': [], 'member1': []}, verify=verify, publish=False, mutate=lambda doc: add_deps(doc, Path(t) / 'packet'))
    with tmp() as t:
        d = packet(t, [{'url': served, 'device': 'core1'}, {'url': served, 'device': 'member1'}]); f = Fake(t)
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert [u for u, _ in f.http_log].count(served) == 1 and 'verify %s: ok' % served in f.said, f.said
        m = Fake(t, 'remote', 'member1'); m.runs_dir = Path(t) / 'mruns'; m.updates_body = copy.deepcopy(f.notice['run']); m.deps_published = f.deps_published
        assert rr.main(['follow', '--yes'], m) == 0, m.said
        assert [u for u, _ in m.http_log].count(served) == 1 and 'verify %s: ok' % served in m.said, m.said
    with tmp() as t:        # a check that names no device is asked of a device with steps, and here no device has one
        d = packet(t, [{'url': served}]); f = Fake(t)
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert served not in [u for u, _ in f.http_log], f.http_log

@test
def a_member_follows_a_run_whose_packet_held_a_dependency_set():
    with tmp() as t:
        d = deps_packet(t); f = Fake(t); f.update_rcs = [0]
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        m = Fake(t, 'remote', 'member1'); m.runs_dir = Path(t) / 'mruns'; m.updates_body = copy.deepcopy(f.notice['run'])
        assert rr.main(['follow', '--yes'], m) == 0, m.said
        assert m.events == ['confirm', 'update'] or m.events == ['update'], m.events
        assert 'publish-dependencies' not in m.events and not [a for a in m.argv if 'apt-repo.sh' in ' '.join(a)]

# ---- packet copy
@test
def packet_copy_refuses_symlinks_and_keeps_nothing():
    with tmp() as t:
        d = make_packet(t); (d / 'compose.yml').unlink(); os.symlink('release.json', d / 'compose.yml'); write_sums(d)
        (d / 'SHA256SUMS').write_text((d / 'SHA256SUMS').read_text() + '%s  compose.yml\n' % rr.sha256_file(d / 'release.json'))
        f = Fake(t); pk = rr.load_packet(d)        # a symlink that stays inside the packet passes the old checks...
        assert rr.main(['run', str(d), '--yes'], f) == 1
        assert 'symbolic link' in refused(f)[0] and 'publish' not in f.events and not (f.runs_dir / pk.run_id / 'packet').exists()
    with tmp() as t:        # a symlinked directory component
        import types
        d = make_packet(t); (Path(t) / 'elsewhere').mkdir(); (Path(t) / 'elsewhere' / 'compose.yml').write_text('services: {}\n')
        os.symlink(Path(t) / 'elsewhere', d / 'sub')
        (d / 'SHA256SUMS').write_text('%s  release-run.json\n%s  sub/compose.yml\n' % (rr.sha256_file(d / 'release-run.json'), rr.sha256_file(Path(t) / 'elsewhere' / 'compose.yml')))
        f = Fake(t)
        try: rr.copy_packet(f, types.SimpleNamespace(directory=d), f.root / 'dest'); assert False
        except rr.Refused as r: assert 'symbolic link' in r.why and not (f.root / 'dest').exists()

@test
def packet_copy_ignores_swaps_after_the_copy_and_catches_swaps_during_it():
    with tmp() as t:
        d = full_packet(t); f = Fake(t); f.update_rcs = [0]
        f.on_publish = lambda kind: (d / 'compose.yml').write_text('services: {evil: {}}\n') or (d / 'debs' / 'isle-mesh-cli_1.deb').write_bytes(b'evil')
        seen = []
        real = f.run
        def run(argv, stream=False, timeout=None):
            if argv[0] == 'bash' and Path(argv[-1]).name in ('debs', 'release.json'):
                root = Path(argv[-1]).parent if Path(argv[-1]).name == 'release.json' else Path(argv[-1]).parent
                seen.append({n: rr.sha256_file(root / n) for n in ('release-run.json',)} | {'path': str(argv[-1])})
            return real(argv, stream, timeout)
        f.run = run
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert all(str(f.runs_dir) in s['path'] for s in seen) and len(seen) == 2          # every publish read the copy, not the original
        assert (d / 'compose.yml').read_text() != 'services: {}\n'                       # the swap really happened on the original
    with tmp() as t:        # direct: swap between load_packet and the copy -> refused by the hash taken WHILE copying
        d = make_packet(t); pk = rr.load_packet(d); (d / 'compose.yml').write_text('swapped'); f = Fake(t)
        try: rr.copy_packet(f, pk, f.root / 'dest'); assert False
        except rr.Refused as r: assert 'checksum mismatch' in r.why and not (f.root / 'dest').exists()
    with tmp() as t:        # a good copy verifies, has the same run id, and later edits of the original do not touch it
        d = make_packet(t); pk = rr.load_packet(d); f = Fake(t); dest = f.root / 'dest'
        rr.copy_packet(f, pk, dest); (d / 'compose.yml').write_text('swapped')
        assert rr.load_packet(dest).run_id == pk.run_id and oct(dest.stat().st_mode & 0o777) == '0o700'
        assert oct((dest / 'release.json').stat().st_mode & 0o777) == '0o600'
        assert sorted(p.name for p in dest.iterdir()) == ['SHA256SUMS', 'compose.yml', 'release-run.json', 'release.json']

@test
def packet_copy_is_kept_on_failure_removed_on_success_and_refused_without_space():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.install_rc = 1; pk = rr.load_packet(d)
        assert rr.main(['run', str(d), '--yes'], f) == 1 and (f.runs_dir / pk.run_id / 'packet').is_dir()
        f2 = Fake(t); assert rr.main(['run', str(d), '--yes'], f2) == 0 and not (f.runs_dir / pk.run_id / 'packet').exists()
    with tmp() as t:
        d = make_packet(t); f = Fake(t); f.free = 1024; pk = rr.load_packet(d)
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'not enough free space' in refused(f)[0] and 'publish' not in f.events
        assert not (f.runs_dir / pk.run_id / 'packet').exists()
    with tmp() as t:        # an unusable (stale) copy is replaced from the original
        d = make_packet(t); f = Fake(t); pk = rr.load_packet(d); copy = f.runs_dir / pk.run_id / 'packet'
        copy.mkdir(parents=True); (copy / 'junk').write_text('x'); f.install_rc = 1
        assert rr.main(['run', str(d), '--yes'], f) == 1 and sorted(p.name for p in copy.iterdir()) == ['SHA256SUMS', 'compose.yml', 'release-run.json', 'release.json']

# ---- module-add
MOD_STEP = [{'verb': 'module-add', 'instance': 'polari-x', 'module': 'mod-a'}]
def module_world(t, **kw):
    d = make_packet(t, devices={'core1': MOD_STEP}, publish=False); f = Fake(t); f.allow_module = True
    f.files[str(f.polari_dir / 'polari-x' / 'deployment.json')] = kw.get('record', {'name': 'polari-x', 'modules': 'islemesh', 'backend_url': 'https://api.polari-x.isle'})
    f.texts[str(f.polari_dir / 'polari-x' / 'docker-compose.yml')] = 'POLARI_MODULES=islemesh\n'
    return d, f

@test
def module_add_runs_the_real_spelling_and_checks_the_record_compose_and_backend():
    with tmp() as t:
        d, f = module_world(t)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said
        assert ['python3', str(f.scripts / 'operations.py'), 'run', 'polari', 'module', 'add', 'mod-a', '--to', 'polari-x'] in f.argv
        assert f.files[str(f.polari_dir / 'polari-x' / 'deployment.json')]['modules'] == 'islemesh,mod-a'
        asked = [u for u, _ in f.http_log if u.endswith('/api/modules/status')]
        assert asked and set(asked) == {'https://api.polari-x.isle/api/modules/status'}, asked     # the instance's own backend, not the core's
    with tmp() as t:        # the backend never becomes ready
        d, f = module_world(t); f.modules_ok_after = 10 ** 6
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'modules ready' in refused(f)[0]
    with tmp() as t:        # the backend is up and the module is not: "ok" alone is not the answer
        d, f = module_world(t); f.modules_stuck = ('mod-a',)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'does not say module mod-a is online' in refused(f)[0], refused(f)
    with tmp() as t:        # an instance without a backend of its own: refused before anything is changed
        d, f = module_world(t, record={'name': 'polari-x', 'modules': 'islemesh'})
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'names no backend of its own' in refused(f)[0] and 'module-add' not in f.events

@test
def module_add_refuses_when_nothing_would_survive_an_update():
    with tmp() as t:        # no durable record key at all: refused BEFORE anything changes
        d, f = module_world(t, record={'name': 'polari-x'})
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'would not survive the next update' in refused(f)[0] and 'module-add' not in f.events
    with tmp() as t:        # the add ran but deployment.json did not learn it (CLI without the durable record change)
        d, f = module_world(t); f.module_writes = False
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'not in deployment.json' in refused(f)[0] and 'e' * 32 in refused(f)[0]
    with tmp() as t:        # recorded, but the compose POLARI_MODULES lacks it
        d, f = module_world(t)
        real = f.run
        def run(argv, stream=False, timeout=None):
            out = real(argv, stream, timeout)
            if 'module' in argv: f.texts[str(f.polari_dir / 'polari-x' / 'docker-compose.yml')] = 'POLARI_MODULES=islemesh\n'
            return out
        f.run = run
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'POLARI_MODULES of polari-x does not list mod-a' in refused(f)[0]
    with tmp() as t:        # an older installed CLI refuses by the journal allowlist
        d, f = module_world(t); f.allow_module = False
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'no journaled' in refused(f)[0] and 'module-add' not in f.events

# ---- instance-deploy
DEPLOY_STEP = [{'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['islemesh', 'mod_a', 'mod_b']}]
def deploy_world(t, step=None, **kw):
    d = make_packet(t, devices={'core1': step or DEPLOY_STEP}, publish=False); f = Fake(t); f.allow_module = True
    for key, value in kw.items(): setattr(f, key, value)
    return d, f

@test
def instance_deploy_shape_is_closed():
    bad = [{'verb': 'instance-deploy', 'instance': 'mech'},                                              # no modules
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': 'islemesh,mod_a'},                 # a list, not a string
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': []},
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['a', 'a']},
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['a b']},
           {'verb': 'instance-deploy', 'instance': 'Mech', 'modules': ['a']},
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['a'], 'role': 'all'},
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['a'], 'role': 'frontend'},        # a frontend alone names its backend
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['a'], 'frontendOrigin': 'http://mech.isle'},
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['a'], 'backendUrl': 'https://api.mech.example'},
           {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['a'], 'memory': '4g'}]            # closed: no key it does not know
    for step in bad:
        try: rr.validate_step(step, 'x')
        except rr.PacketError: continue
        raise AssertionError('taken: %r' % step)
    for step in (DEPLOY_STEP[0], dict(DEPLOY_STEP[0], role='backend', frontendOrigin='https://shop.isle'),
                 dict(DEPLOY_STEP[0], role='frontend', backendUrl='https://api.mech.isle')):
        rr.validate_step(step, 'x')
    assert 'with 3 module(s): islemesh, mod_a, mod_b' in rr.describe_step(DEPLOY_STEP[0]) and rr.step_name(DEPLOY_STEP[0]) == 'instance-deploy mech'

@test
def instance_deploy_starts_once_with_the_whole_list_and_checks_every_module():
    with tmp() as t:
        d, f = deploy_world(t)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said
        assert f.argv.count(['python3', str(f.scripts / 'operations.py'), 'run', 'polari', 'instance', 'deploy', '--name', 'mech', '--modules',
                             'islemesh,mod_a,mod_b', '--role', 'both', '--frontend-origin', 'https://mech.isle']) == 1, f.argv
        assert f.events.count('instance-deploy') == 1 and 'retry' not in f.events
        asked = [u for u, _ in f.http_log if u.endswith('/api/modules/status')]
        assert asked and set(asked) == {'https://api.mech.isle/api/modules/status'}, asked       # its own backend, not the core's
        f2 = Fake(t); f2.allow_module = True                                                     # a rerun skips the finished step
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f2) == 0 and 'instance-deploy' not in f2.events
    with tmp() as t:        # a backend alone keeps the frontend origin of the deploy unless the packet names one
        d, f = deploy_world(t, [dict(DEPLOY_STEP[0], role='backend')])
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0 and '--frontend-origin' not in f.deploy_argv, f.deploy_argv
    with tmp() as t:        # one module of the list never comes online: the others being online is not the answer
        d, f = deploy_world(t, modules_stuck=('mod_b',))
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and '1 of 3 module(s) not online yet: mod_b' in refused(f)[0], refused(f)
    with tmp() as t:        # the wait is sized to the list: 600 s and 45 s a module
        d, f = deploy_world(t, modules_ok_after=700)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said
        d2, f2 = deploy_world(t + '/b', modules_ok_after=600 + 45 * 3 + 60)          # past the budget: resumed once, by itself
        assert rr.main(['run', str(d2), '--yes', '--no-wait'], f2) == 0, f2.said
        assert any('ran out' in l and 'Resuming once' in l for l in f2.said), f2.said
        limit = 600 + 45 * 3
        d3, f3 = deploy_world(t + '/c', modules_ok_after=limit + limit // 2 + 60)     # past the budget and its one resume
        assert rr.main(['run', str(d3), '--yes', '--no-wait'], f3) == 1 and 'instance mech ready' in refused(f3)[0] and 'a' * 32 in ''.join(f3.said)

@test
def instance_deploy_that_gave_up_on_health_is_waited_for_and_finished_by_the_same_operation():
    with tmp() as t:        # the deploy's own 300 s health wait ran out; the instance comes up later
        d, f = deploy_world(t, deploy_rc=1, deploy_retry_rc=0, modules_ok_after=400)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said
        assert f.events.count('instance-deploy') == 1 and f.events.count('retry') == 1 and f.retry_argv[-2:] == ['retry', 'a' * 32], f.events
        assert f.events.index('instance-deploy') < f.events.index('retry') and any('ended without success' in l for l in f.said)
    with tmp() as t:        # ... and the retry fails too
        d, f = deploy_world(t, deploy_rc=1, deploy_retry_rc=1)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'did not finish on the one retry' in refused(f)[0]
    with tmp() as t:        # it failed before it wrote anything: nothing to wait for
        d, f = deploy_world(t, deploy_rc=1, deploy_writes=False)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'left no deployment.json' in refused(f)[0] and 'retry' not in f.events
    with tmp() as t:        # it failed and never came up
        d, f = deploy_world(t, deploy_rc=1, deploy_retry_rc=0, modules_ok_after=10 ** 6)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'instance mech ready' in refused(f)[0] and 'retry' not in f.events

@test
def instance_deploy_refuses_what_it_cannot_stand_behind():
    with tmp() as t:        # the name is taken by another composition: refused before anything changes
        d, f = deploy_world(t)
        f.files[str(f.polari_dir / 'mech' / 'deployment.json')] = {'name': 'mech', 'role': 'both', 'modules': 'islemesh', 'backend_url': 'https://api.mech.isle'}
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'is on this device already' in refused(f)[0] and 'instance-deploy' not in f.events
    with tmp() as t:        # the same instance, already there with exactly this list: the deploy is run again (it changes nothing) and checked
        d, f = deploy_world(t)
        f.files[str(f.polari_dir / 'mech' / 'deployment.json')] = {'name': 'mech', 'role': 'both', 'modules': 'islemesh,mod_a,mod_b', 'backend_url': 'https://api.mech.isle'}
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0 and f.events.count('instance-deploy') == 1, f.said
    with tmp() as t:        # the compose file does not carry the list
        d, f = deploy_world(t, deploy_compose='islemesh')
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'POLARI_MODULES of mech is not the list' in refused(f)[0]
    with tmp() as t:        # an older installed CLI refuses by the journal allowlist
        d, f = deploy_world(t); f.allow_module = False
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'no journaled "polari instance deploy"' in refused(f)[0] and 'instance-deploy' not in f.events

@test
def instance_deploy_spelling_is_one_the_journal_takes():
    import operations
    for step in (DEPLOY_STEP[0], dict(DEPLOY_STEP[0], role='backend', frontendOrigin='https://shop.isle'),
                 dict(DEPLOY_STEP[0], role='frontend', backendUrl='https://api.mech.isle')):
        assert operations.request(rr.instance_deploy_args(step)) == rr.instance_deploy_args(step)

# ---- hotfix
HOTFIX_STEP = [{'verb': 'hotfix', 'name': 'storage-units'}]
@test
def hotfix_step_shape_is_checked_but_an_unknown_name_is_not_a_packet_error():
    with tmp() as t:
        d = make_packet(t, devices={'core1': [{'verb': 'hotfix', 'name': 'some-future-fix'}]}, publish=False)
        assert rr.main(['check', str(d)], Fake(t)) == 0
    for bad in ({'verb': 'hotfix'}, {'verb': 'hotfix', 'name': 'Bad Name'}, {'verb': 'hotfix', 'name': '../x'}, {'verb': 'hotfix', 'name': 'a', 'extra': 1},
                {'verb': 'hotfix', 'name': ''}, {'verb': 'hotfix', 'name': 'x' * 65}):
        with tmp() as t:
            d = make_packet(t, devices={'core1': [bad]}, publish=False)
            try: rr.load_packet(d); raise AssertionError('accepted %r' % bad)
            except rr.PacketError: pass

@test
def hotfix_step_runs_the_journaled_apply_and_failures_are_clean():
    with tmp() as t:
        d = make_packet(t, devices={'core1': HOTFIX_STEP}, publish=False); f = Fake(t); f.allow_module = True
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said
        assert f.hotfix_argv == ['hotfix', 'apply', 'storage-units', '--yes'] and f.events.count('hotfix') == 1
        pk = rr.load_packet(d); step = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())['steps'][0]
        assert step['state'] == 'done' and step['operationId'] == 'd' * 32 and 'storage-units' in step['detail'], step
        f2 = Fake(t); f2.allow_module = True      # a rerun skips the finished step
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f2) == 0 and 'hotfix' not in f2.events
    with tmp() as t:        # the installed CLI of the device does not know the name (hotfix.py exits 2)
        d = make_packet(t, devices={'core1': HOTFIX_STEP}, publish=False); f = Fake(t); f.allow_module = True; f.hotfix_rc = 2
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'does not know hotfix storage-units' in refused(f)[0]
    with tmp() as t:        # the fix itself failed
        d = make_packet(t, devices={'core1': HOTFIX_STEP}, publish=False); f = Fake(t); f.allow_module = True; f.hotfix_rc = 1
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'failed (exit 1)' in refused(f)[0] and 'd' * 32 in refused(f)[0]
    with tmp() as t:        # an older CLI without the journaled verb
        d = make_packet(t, devices={'core1': HOTFIX_STEP}, publish=False); f = Fake(t)
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'no journaled' in refused(f)[0] and 'hotfix' not in f.events

BACKUP_STEP = {'verb': 'backup'}

@test
def backup_step_takes_a_device_backup_first_and_a_failed_one_is_a_warning_not_a_stop():
    steps = [BACKUP_STEP] + HOTFIX_STEP
    did = lambda fake: [e for e in fake.events if e in ('backup', 'hotfix')]
    with tmp() as t:
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.allow_module = True
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said
        assert f.backup_argv == ['backup', 'create', '--yes'] and did(f) == ['backup', 'hotfix'], f.events
        pk = rr.load_packet(d); got = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())['steps']
        assert got[0]['state'] == 'done' and got[0]['operationId'] == 'b' * 32 and 'read back' in got[0]['detail'], got[0]
        assert got[0]['key'] == 'step:0:backup' and got[1]['verb'] == 'hotfix' and got[1]['state'] == 'done', got
        assert rr.step_name(BACKUP_STEP) == 'backup'
        assert rr.describe_step(BACKUP_STEP).startswith('take a device-backup of this device')
        f2 = Fake(t); f2.allow_module = True      # a rerun takes no second device-backup
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f2) == 0 and did(f2) == []
    warnings = lambda fake: [l for l in fake.said if l.startswith('WARNING')]
    with tmp() as t:        # not complete: a warning, the run goes on, and the warning is said again at the end
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.allow_module = True; f.backup_rc = 1
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0 and did(f) == ['backup', 'hotfix'], f.events
        assert not refused(f) and len(warnings(f)) == 2, f.said
        assert 'the device-backup is not complete (exit 1)' in warnings(f)[0] and 'The release goes on' in warnings(f)[0]
        done = next(i for i, l in enumerate(f.said) if l.startswith('Core core1 is done'))
        assert f.said.index(warnings(f)[1]) > done and 'WITHOUT a complete device-backup' in warnings(f)[1] and 'core1' in warnings(f)[1], f.said
        pk = rr.load_packet(d); receipt = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text()); got = receipt['steps']
        assert receipt['state'] == 'done' and got[0]['state'] == 'warning' and got[0]['operationId'] == 'b' * 32 and 'exit 1' in got[0]['detail'], got[0]
        assert got[1]['verb'] == 'hotfix' and got[1]['state'] == 'done', got
        fact = json.loads(rr.report_fact(str(f.runs_dir)))        # what the core's table of the members shows
        assert fact['state'] == 'done' and fact['step'].startswith('WARNING, no complete device-backup: the device-backup is not complete'), fact
        said = Fake(t); said.runs_dir = f.runs_dir; rr.cmd_status(said, pk.run_id)
        assert any(l.strip().startswith('warning') and 'exit 1' in l for l in said.said), said.said
    with tmp() as t:        # an older installed CLI without the journaled verb: a warning too, and the next step runs
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t)
        f.journal_allows = lambda args: args[:1] != ['backup']
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0 and did(f) == ['hotfix'], (f.events, f.said)
        assert 'no journaled "backup create"' in warnings(f)[0] and 'WITHOUT a complete device-backup' in warnings(f)[-1]
    with tmp() as t:        # a later step fails: the run is refused as before, and the backup warning is still said at the end
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.backup_rc = 1
        f.journal_allows = lambda args: args[:1] == ['backup']
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1 and 'hotfix' in refused(f)[0], f.said
        assert f.said.index(warnings(f)[-1]) > f.said.index(refused(f)[0]) and 'WITHOUT a complete device-backup' in warnings(f)[-1]
    assert 'goes on and says so at the end' in rr.describe_step(BACKUP_STEP)
    for bad in ({'verb': 'backup', 'slot': 'long-term'}, {'verb': 'backup', 'name': 'x'}, {'verb': 'backup', 'to': '/somewhere'}):
        with tmp() as t:    # the step takes no parameter: where it lives and what it holds is the device's own
            d = make_packet(t, devices={'core1': [bad]}, publish=False)
            try: rr.load_packet(d); raise AssertionError(bad)
            except rr.PacketError: pass

@test
def compose_modules_reads_both_compose_formats():
    assert rr.compose_modules(json.dumps({'services': {'backend': {'environment': {'POLARI_MODULES': 'a,b'}}}})) == 'a,b'
    assert rr.compose_modules(json.dumps({'services': {'backend': {'environment': ['X=1', 'POLARI_MODULES=c,d']}}})) == 'c,d'
    assert rr.compose_modules('services:\n  backend:\n    environment:\n      - POLARI_MODULES=e,f\n') == 'e,f'
    assert rr.compose_modules('nothing') == '' and rr.csv_has('a,b', 'a') and not rr.csv_has('ab,c', 'a')

@test
def nothing_is_imported_lazily_after_a_step_has_run():
    import re as _re
    src = Path(rr.__file__).read_text().splitlines()
    inner = [(i, l.strip()) for i, l in enumerate(src) if _re.match(r'\s+(import|from \S+ import) ', l)]
    allowed = {'import names', 'import operations', 'import names, operations   # noqa: F401'}
    # the only function-level imports are in Deps.device / journal_allows / preload, all reached before the first step;
    # release_intake and release_offer are imported where a verb starts (setting, a member's run, intake, offer), never
    # after a step, and release_run only by the __main__ block; release_build is the verb `build`, which runs no step at all
    assert all(l.split('#')[0].strip() in {'import names', 'import operations', 'import names, operations', 'import release_intake',
                                           'import release_offer', 'import release_run', 'import release_build'} for _, l in inner), inner
    for i, l in inner:
        if l.startswith(('import release_intake', 'import release_offer')):
            before = '\n'.join(src[max(0, i - 12):i])
            assert any(mark in before for mark in ('def cmd_setting', 'def cmd_run', "if cmd == 'intake'", "if cmd == 'offer'")), (i, l)
    assert 'def preload' in '\n'.join(src)

@test
def a_stale_notice_is_cured_by_a_rerun_that_publishes_the_packages_again():
    with tmp() as t:        # only apt-repo publish rebuilds the notice, so the rerun must not skip it
        d = full_packet(t); f = Fake(t); f.notice_stale = True
        f.notice = {'id': 'c' * 64, 'publishedAt': datetime.fromtimestamp(f.clock - 3600, timezone.utc).isoformat(), 'packages': [{'file': 'x.deb'}]}
        assert rr.main(['run', str(d), '--yes'], f) == 1 and 'publishes the packages again' in refused(f)[0]
        f2 = Fake(t); f2.update_rcs = [0]; f2.runtime_published = f.runtime_published
        assert rr.main(['run', str(d), '--yes'], f2) == 0, f2.said
        assert f2.events[0] == 'publish-debs' and 'publish-runtime' not in f2.events and 'notice' in f2.events, f2.events

@test
def an_update_apply_that_died_mid_step_is_applied_again_not_trusted():
    steps = [{'verb': 'update-apply', 'releaseId': RELID}]
    with tmp() as t:        # desired-release.json is written BEFORE the reconcile, so after a killed attempt it proves nothing
        d = make_packet(t, devices={'core1': steps}, publish=False); f = Fake(t); f.files[rr.DESIRED_RELEASE] = {'id': RELID}
        pk = rr.load_packet(d)
        rr.Receipt(f, pk.run_id, 'core1', pk.record).begin('step:0:update-apply', 'update-apply', 'died here')
        f.update_rcs = [0]
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert 'update' in f.events
        step = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())['steps'][0]
        assert step['attempts'] == 2 and 'applied' in step['detail'], step

@test
def the_wrong_role_is_refused_before_anyone_is_asked_for_a_password():
    with tmp() as t:        # user ruling 2026-11-17: core-only is accepted; a member must be told so, without sudo
        d = make_packet(t)
        for verb, argv in (('run', ['run', str(d)]), ('approval-key', ['approval-key'])):
            for root in (False, True):
                f = Fake(t, 'remote', 'member1'); f.root_user = root
                assert rr.main(argv, f) == 1 and len(f.said) == 1 and not f.events, f.said
                line = f.said[0]
                assert line.startswith('REFUSED') and 'works on the core only' in line and 'this device is member1 (a member)' in line and 'sudo' not in line, line
        for root in (False, True):
            f = Fake(t, 'core', 'core1'); f.root_user = root; f.updates_body = {}
            assert rr.main(['follow'], f) == 1 and len(f.said) == 1 and not f.events, f.said
            assert 'works on a member only' in f.said[0] and 'this device is core1 (the core)' in f.said[0] and 'sudo isle release run' in f.said[0]
            assert rr.main(['follow', '--auto'], f) == 0 and len(f.said) == 1          # the timer stays silent on a core
        f = Fake(t, '', 'loner'); f.root_user = False
        assert rr.main(['run', str(d)], f) == 1 and "not set up as a core or a member (agent mode is '')" in f.said[0]
        f = Fake(t, 'core', 'core1'); f.root_user = False       # the right role without root still gets the sudo line
        assert rr.main(['run', str(d)], f) == 1 and f.said == ['This changes the device. Type: sudo isle release run %s' % d]
        f = Fake(t, 'remote', 'member1'); f.root_user = False; f.updates_body = {}
        assert rr.main(['follow'], f) == 1 and f.said == ['This changes the device. Type: sudo isle release follow']

@test
def a_star_leaves_out_members_the_core_has_not_heard_from_and_says_so_before_the_prompt():
    old = lambda f, days: datetime.fromtimestamp(f.clock - days * 86400, timezone.utc).isoformat()
    with tmp() as t:
        d = make_packet(t, devices={'*': [{'verb': 'update-apply', 'releaseId': RELID}]}, publish=False); f = Fake(t)
        f.device_list += [{'name': 'old-host', 'agent_mode': 'remote', 'is_mock': False, 'last_seen': old(f, 11)},
                          {'name': 'never-seen', 'agent_mode': 'remote', 'is_mock': False, 'last_seen': None}]
        f.answer = False
        assert rr.main(['run', str(d)], f) == 1 and f.events == ['confirm'], f.said       # shown BEFORE the confirmation
        text = '\n'.join(f.said)
        assert '"every device" is, right now: member1, member2' in text, text
        assert 'left out, not heard from in 24 h: old-host (last seen %s)' % old(f, 11) in text and 'never-seen (last seen never)' in text, text
        f.answer, f.said = True, []
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert json.loads(f.notice['run']['approval']['payload'])['devices'] == ['core1', 'member1', 'member2']
        assert not any(l.startswith('  old-host') or l.startswith('  never-seen') for l in f.said), f.said   # not waited on
    with tmp() as t:        # a name written out is included whatever its last report: the reviewer chose it
        d = make_packet(t, devices={'*': [{'verb': 'update-apply', 'releaseId': RELID}], 'old-host': []}, publish=False); f = Fake(t)
        f.device_list.append({'name': 'old-host', 'agent_mode': 'remote', 'is_mock': False, 'last_seen': old(f, 11)})
        f.member_state['old-host'] = 'done'
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said
        assert 'old-host' in json.loads(f.notice['run']['approval']['payload'])['devices']
    with tmp() as t:        # no "*": the device list is not read for the summary
        d = make_packet(t, devices={'member1': [{'verb': 'update-apply', 'releaseId': RELID}]}, publish=False); f = Fake(t); f.answer = False
        assert rr.main(['run', str(d)], f) == 1 and not any('every device' in l for l in f.said) and not f.http_log, f.http_log

# ---- the start setting (the user, 2026-11-16/17: core-only or any device, behind a setting; the warning follows it)
@test
def the_start_setting_defaults_to_core_only_and_is_changed_on_the_core_alone():
    with tmp() as t:
        f = Fake(t)
        assert rr.main(['setting'], f) == 0 and f.said[0] == 'Start setting of this isle: core-only (the default, never set)', f.said
        text = '\n'.join(f.said)
        assert 'any-device' in text and 'root on any paired member can release to the whole isle' in text and 'sudo isle release setting' in text, text
        assert not f.setting_file.exists() and not f.events                       # showing it writes nothing
        f = Fake(t); f.root_user = False                                           # the right device without root: the sudo line
        assert rr.main(['setting', 'core-only'], f) == 1 and f.said == ['This changes the isle. Type: sudo isle release setting core-only']
        assert not f.setting_file.exists() and not f.events
        f = Fake(t)
        assert rr.main(['setting', 'core-only'], f) == 0, f.said
        record = json.loads(f.setting_file.read_text())
        assert record == {'start': 'core-only', 'setAt': f.now(), 'setOn': 'core1'}, record
        assert f.events == ['notice-setting'] and f.notice['startSetting'] == record and f.notice['command'] == 'keep me'
        assert 'Published to the members' in f.said[-1], f.said
        f.said = []
        assert rr.main(['setting'], f) == 0 and f.said[0] == 'Start setting of this isle: core-only (set %s on core1)' % record['setAt'], f.said

@test
def any_device_cannot_be_chosen_while_the_core_cannot_read_what_it_needs_to_take_an_offer():
    with tmp() as t:
        f = Fake(t); f.root_user = False                                           # what the core reads for it is root-only: sudo first
        assert rr.main(['setting', 'any-device'], f) == 1 and f.said == ['This changes the isle. Type: sudo isle release setting any-device']
        assert not f.events and not f.setting_file.exists()
        f = Fake(t)
        assert rr.main(['setting', 'any-device'], f) == 1 and len(f.said) == 1 and not f.events, f.said
        line = f.said[0]
        assert line.startswith('REFUSED: setting on core1: any-device cannot be chosen: the core cannot take a packet from a member: '
                               'the member list of the certificate authority cannot be read on this core'), line
        assert 'stays core-only; nothing was changed' in line and not f.setting_file.exists(), line
        f = Fake(t)                                                                # the root-owned record is what the core goes by
        f.setting_file.parent.mkdir(parents=True); f.setting_file.write_text(json.dumps({'start': 'any-device'}))
        assert rr.core_start_setting(f)[0] == 'any-device'
        f.setting_file.write_text(json.dumps({'start': 'everywhere'}))             # a value nobody knows = the default
        assert rr.core_start_setting(f) == ('core-only', None)
        assert rr.main(['setting'], f) == 0 and f.said[0].startswith('Start setting of this isle: core-only'), f.said
        f = Fake(t)
        assert rr.main(['setting', 'everywhere'], f) == 2 and 'the start setting is one of: core-only, any-device' in f.said[0], f.said
        assert rr.main(['setting', 'core-only', 'extra'], f) == 2

@test
def the_setting_is_recorded_on_the_core_even_when_the_notice_cannot_be_written():
    with tmp() as t:
        f = Fake(t); f.notice_setting_fails = True
        assert rr.main(['setting', 'core-only'], f) == 0, f.said
        assert json.loads(f.setting_file.read_text())['start'] == 'core-only' and 'startSetting' not in f.notice
        assert 'the release notice could not be updated' in f.said[-1] and 'after the next publication' in f.said[-1], f.said

@test
def a_member_reads_the_start_setting_from_the_core_and_its_refusal_follows_it():
    with tmp() as t:
        d = make_packet(t)
        def member(**kw):
            f = Fake(t, 'remote', 'member1'); f.root_user = False
            for k, v in kw.items(): setattr(f, k, v)
            return f
        f = member()                                                               # a core that publishes no setting = the default
        assert rr.main(['run', str(d)], f) == 1 and len(f.said) == 1 and not f.events, f.said
        assert f.said[0] == ('REFUSED: run on member1: the start setting of this isle is core-only, so isle release run works on the '
                             'core only; this device is member1 (a member). Run it on the core device of the isle.'), f.said[0]
        f.said = []
        assert rr.main(['setting'], f) == 0 and f.said[0] == 'Start setting of this isle: core-only (the default; the core publishes no setting)', f.said
        f = member(); f.notice['startSetting'] = {'start': 'core-only', 'setAt': 'T0', 'setOn': 'core1'}
        assert rr.main(['run', str(d)], f) == 1 and 'the start setting of this isle is core-only, so isle release run works on the core only' in f.said[0]
        f.said = []
        assert rr.main(['setting'], f) == 0 and f.said[0] == 'Start setting of this isle, as the core publishes it: core-only', f.said
        f = member(updates_down=True)                                              # the core cannot be asked: still refused, and it says why
        assert rr.main(['run', str(d)], f) == 1 and len(f.said) == 1, f.said
        assert 'the start setting of this isle is not known here (the core did not answer), and until it is, isle release run works on the core only' in f.said[0], f.said[0]
        assert 'sudo' not in f.said[0]
        f.said = []
        assert rr.main(['setting'], f) == 0 and f.said[0] == 'Start setting of this isle: not known on member1 (the core did not answer). The default is core-only.', f.said
        f = member(); f.notice['startSetting'] = {'start': 'any-device'}          # any-device published: the member offers, which needs root
        assert rr.main(['run', str(d)], f) == 1 and len(f.said) == 1 and not f.events, f.said
        assert f.said[0] == 'This offers the packet to the core, which runs it across the isle. Type: sudo isle release run %s' % d, f.said[0]
        f = member(root_user=True); f.notice['startSetting'] = {'start': 'any-device'}     # ...and a pairing the core can name
        assert rr.main(['run', str(d)], f) == 1 and len(f.said) == 1 and not f.events, f.said
        assert f.said[0].startswith('REFUSED: run on member1: the pairing of this device with the core cannot be read'), f.said[0]
        for root in (False, True):                                                 # a member cannot change it, and is not asked for a password
            f = member(); f.root_user = root
            assert rr.main(['setting', 'core-only'], f) == 1 and len(f.said) == 1 and not f.events, f.said
            assert 'isle release setting works on the core only; this device is member1 (a member)' in f.said[0] and 'sudo' not in f.said[0], f.said[0]
            assert not f.setting_file.exists()
        f = Fake(t, '', 'loner')
        assert rr.main(['setting'], f) == 1 and 'not set up as a core or a member' in f.said[0], f.said

@test
def the_notice_writer_replaces_the_start_setting_and_keeps_the_run():
    import subprocess
    with tmp() as t:
        env = dict(os.environ, DATABASE_PATH=str(Path(t) / 'db.sqlite')); notice = Path(t) / 'isle-release.json'
        write = lambda key, body: subprocess.run([sys.executable, '-c', rr.NOTICE_WRITE] + key, input=body, text=True, capture_output=True, env=env)
        assert write(['startSetting'], '{"start": "core-only"}').returncode != 0 and not notice.exists()
        notice.write_text(json.dumps({'id': 'i', 'packages': [1], 'run': {'runId': 'x'}}))
        p = write(['startSetting'], '{"start": "core-only"}'); assert p.returncode == 0, p.stderr
        assert json.loads(notice.read_text()) == {'id': 'i', 'packages': [1], 'run': {'runId': 'x'}, 'startSetting': {'start': 'core-only'}}
        p = write(['run'], '{"runId": "y"}'); assert p.returncode == 0, p.stderr
        assert json.loads(notice.read_text())['startSetting'] == {'start': 'core-only'} and json.loads(notice.read_text())['run'] == {'runId': 'y'}
        before = notice.read_text()
        assert write(['packages'], '[]').returncode != 0 and notice.read_text() == before      # only the named keys may be replaced
        p = write(['intake'], '{"answers": {}}'); assert p.returncode == 0, p.stderr           # the core's answers to offered packets
        assert json.loads(notice.read_text())['intake'] == {'answers': {}} and json.loads(notice.read_text())['run'] == {'runId': 'y'}

# ---- revisions after release 105: one file enough, measured budgets, a definite no stops at once
import wait_limits as wl

@test
def a_definite_no_from_the_catalog_stops_the_wait_with_the_reason():
    """Release 105 waited 40 min for a store app the core's backend had no entry for. A 404 now stops after the grace."""
    def install_first(doc): doc['devices']['core1'] = [{'verb': 'store-install', 'app': APP, 'version': VER, 'manifestSha256': MSHA},
                                                       {'verb': 'update-apply', 'releaseId': 'published'}]
    with tmp() as t:
        d = full_packet(t, mutate=install_first); f = Fake(t); f.catalog_needs_update = True
        start = f.clock
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 1
        why = refused(f)[0]
        assert 'waiting cannot help' in why and 'no catalog entry for ' + APP in why and "update-apply before its store-install" in why, why
        assert f.clock - start < f.definite_grace + 4 * f.poll_interval + 3600, f.clock - start    # not the whole wait limit
        assert 'install' not in f.events
    with tmp() as t:        # a slow yes (an old descriptor) is still waited for
        d = make_packet(t); f = Fake(t); f.descriptor_after = 600
        assert rr.main(['run', str(d), '--yes', '--no-wait'], f) == 0, f.said

@test
def a_check_of_a_name_another_device_deploys_runs_on_that_device():
    """Release 105's placement: the core checked buildings.isle before econ-core had started; that check is econ-core's."""
    doc = {'devices': {'core1': [{'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['islemesh']}],
                       'member1': [{'verb': 'instance-deploy', 'instance': 'buildings', 'modules': ['islemesh']}]},
           'verify': [{'url': 'https://api.mech.isle/api/health'}, {'url': 'https://buildings.isle/'},
                      {'url': 'https://api.buildings.isle/api/health'}, {'url': 'https://elsewhere.isle/'},
                      {'url': 'https://buildings.isle/x', 'device': 'core1'}]}
    core = [c['url'] for c in rr.verify_for(doc, 'core1')]
    member = [c['url'] for c in rr.verify_for(doc, 'member1')]
    assert core == ['https://api.mech.isle/api/health', 'https://elsewhere.isle/', 'https://buildings.isle/x'], core
    assert member == ['https://buildings.isle/', 'https://api.buildings.isle/api/health', 'https://elsewhere.isle/'], member
    assert rr.check_owner(doc, {'url': 'https://buildings.isle/'}) == 'member1' and rr.check_owner(doc, {'url': 'https://x.isle/'}) is None

@test
def the_question_shows_in_status_while_the_run_waits_for_it():
    with tmp() as t:
        d = make_packet(t); f = Fake(t); seen = []
        def confirm(prompt):
            g = Fake(t); g.runs_dir = f.runs_dir; rr.cmd_status(g); seen.extend(g.said); return False
        f.confirm = confirm
        assert rr.main(['run', str(d)], f) == 1 and 'Not confirmed; nothing was changed.' in f.said
        assert any(l.startswith('WAITING FOR AN ANSWER') and 'Run this release now?' in l and 'test run' in l for l in seen), seen
        assert not (f.runs_dir / rr.QUESTION).exists()                 # answered: the record is gone
        g = Fake(t); g.runs_dir = f.runs_dir; rr.cmd_status(g)
        assert not any('WAITING FOR AN ANSWER' in l for l in g.said), g.said

@test
def members_are_waited_for_by_their_measured_time_and_the_dns_pass_is_nudged():
    with tmp() as t:
        d = make_packet(t); f = Fake(t)
        f.member_state = {'member1': lambda age: 'running' if age < 400 else 'done'}
        assert rr.main(['run', str(d), '--yes'], f) == 0, f.said
        assert 'dns-reconcile' in f.events                                 # the core's DNS pass ran while member1 worked
        rid = f.notice['run']['runId']; receipt = json.loads((f.runs_dir / rid / 'receipt.json').read_text())
        assert receipt['state'] == 'done' and [m['device'] for m in receipt['members']] == ['member1'], receipt.get('members')
        assert all(not s['key'].startswith('member:') for s in receipt['steps'])
        took = wl.measured(f.runs_dir, lambda e: e.get('verb') == rr.MEMBER_WAIT_VERB)
        assert took and took >= 300, took
    with tmp() as t:        # the floor grows with the instances a member deploys; records raise it to three times the longest
        f = Fake(t)
        doc = {'devices': {'core1': [], 'member1': [{'verb': 'instance-deploy', 'instance': 'b', 'modules': ['a', 'b', 'c', 'd']}]}}
        assert rr.member_wait_minutes(f, doc, ['member1']) == (30 * 60 + 600 + 45 * 4) / 60.0
        run = f.runs_dir / ('c' * 64); run.mkdir(parents=True)
        (run / 'receipt.json').write_text(json.dumps({'steps': [], 'members': [{'verb': rr.MEMBER_WAIT_VERB, 'state': 'done',
            'startedAt': '2026-12-19T10:00:00+00:00', 'finishedAt': '2026-12-19T11:00:00+00:00'}]}))
        assert rr.member_wait_minutes(f, doc, ['member1']) == 180.0

@test
def served_waits_take_three_times_the_longest_recorded_and_never_less_than_the_floor():
    with tmp() as t:
        f = Fake(t); f.wait_limit = 2400
        assert rr.served_limit(f, 'wait-served:release') == 2400                      # nothing recorded: the floor
        run = f.runs_dir / ('d' * 64); run.mkdir(parents=True)
        step = lambda key, a, b, state='done': {'key': key, 'verb': 'wait-served', 'state': state,
                                                'startedAt': '2026-12-19T10:%02d:00+00:00' % a, 'finishedAt': '2026-12-19T10:%02d:00+00:00' % b}
        (run / 'receipt.json').write_text(json.dumps({'steps': [step('wait-served:release', 0, 15), step('wait-served:baybe', 0, 20),
                                                                step('wait-served:other', 0, 59, 'failed')]}))
        assert rr.served_limit(f, 'wait-served:release') == 2700                      # 15 min x 3
        assert rr.served_limit(f, 'wait-served:new-app') == 3600                      # any store app's: 20 min x 3 (a failed one does not count)
        assert rr.served_limit(f, 'wait-served:dependencies') == 2400

@test
def one_place_for_the_deploy_waits():
    assert wl.readiness_limit(27) == 600 + 45 * 27 == wl.readiness_limit('27') == wl.readiness_limit(','.join(['m'] * 27))
    assert wl.readiness_limit(['a', 'b']) == 690 and wl.readiness_limit() == 600
    assert rr.Deps.deploy_limit == wl.READINESS_BASE and rr.Deps.deploy_limit_per_module == wl.READINESS_PER_MODULE
    assert wl.DNS_WAIT >= 2 * 120                                                     # two of the core's DNS passes
    import inspect, provider_readiness, dns_publication
    assert inspect.signature(dns_publication.publish).parameters['timeout'].default == wl.DNS_WAIT
    assert inspect.signature(provider_readiness.wait).parameters['timeout'].default is None
    sh = (Path(__file__).resolve().parent / 'polari.sh').read_text()
    assert 'provider_readiness.py" "$BACKEND_URL/api/health" --modules' in sh
    rec = (Path(__file__).resolve().parent / 'reconcile.sh').read_text().strip().splitlines()
    assert any('capabilities.py" status --publish' in l and '--periodic' in l for l in rec) and 'WARNING' in rec[-1], rec[-3:]

@test
def a_step_the_installed_cli_does_not_know_is_run_by_the_cli_the_run_installs():
    """Release 105: the 104 core refused instance-deploy, so the placement became a second packet. Now one packet:
    the old CLI publishes, updates the core, and hands the rest to the new CLI in the same command."""
    plan = lambda doc: doc['devices'].update(core1=[{'verb': 'backup'}, {'verb': 'update-apply', 'releaseId': 'published'},
                                                    {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['islemesh', 'mod_a']}])
    old_cli = dict(rr.STEP_KEYS); del old_cli['instance-deploy']
    new_cli = dict(rr.STEP_KEYS)
    with tmp() as t:
        d = full_packet(t, mutate=plan, verify=[])
        f = Fake(t); f.allow_module = True; f.handed = []
        def hand_over(argv):
            f.handed.append(list(argv)); rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(new_cli)
            os.environ[rr.HANDED_OVER_ENV] = '1'
            try: return rr.main(argv, f)
            finally: os.environ.pop(rr.HANDED_OVER_ENV, None)
        f.hand_over = hand_over
        rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(old_cli)
        try:
            assert rr.main(['check', str(d)], f) == 0 and any('does not know devices.core1[2]' in l for l in f.said), f.said
            assert rr.main(['run', str(d), '--no-wait'], f) == 0, f.said
        finally: rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(new_cli)
        assert f.handed == [['run', str(d), '--yes', '--no-wait']], f.handed           # one question, asked once
        assert f.events.count('confirm') == 1 and f.events.count('update') == 1 and f.events.count('publish-debs') == 1, f.events
        assert f.events.index('update') < f.events.index('instance-deploy'), f.events
        rid = f.notice['run']['runId']; receipt = json.loads((f.runs_dir / rid / 'receipt.json').read_text())
        assert receipt['state'] == 'done' and [s['verb'] for s in receipt['steps'] if s['key'].startswith('step:')] == \
            ['backup', 'update-apply', 'instance-deploy'], receipt['steps']
    for bad in (lambda doc: doc['devices'].update(core1=[{'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['islemesh']},
                                                         {'verb': 'update-apply', 'releaseId': 'published'}]),     # unknown before the update
                lambda doc: doc['devices'].update(core1=[{'verb': 'no-such-verb'}])):                              # no update at all
        with tmp() as t:
            d = full_packet(t, mutate=bad); f = Fake(t)
            rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(old_cli)
            try: assert rr.main(['check', str(d)], f) == 1 and 'unknown step verb' in refused(f)[0] and 'in its first steps' in refused(f)[0], f.said
            finally: rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(new_cli)
    with tmp() as t:        # the CLI handed over to must know every step itself: nothing is handed over twice
        d = full_packet(t, mutate=lambda doc: doc['devices'].update(core1=[{'verb': 'update-apply', 'releaseId': 'published'},
                                                                           {'verb': 'no-such-verb'}])); f = Fake(t)
        os.environ[rr.HANDED_OVER_ENV] = '1'
        try: assert rr.main(['check', str(d)], f) == 1 and "unknown step verb 'no-such-verb'" in refused(f)[0], f.said
        finally: os.environ.pop(rr.HANDED_OVER_ENV, None)

@test
def a_member_hands_its_unknown_steps_to_the_cli_its_update_installed():
    plan = lambda doc: doc['devices'].update(member1=[{'verb': 'update-apply', 'releaseId': 'published'},
                                                      {'verb': 'instance-deploy', 'instance': 'buildings', 'modules': ['islemesh']}])
    old_cli = dict(rr.STEP_KEYS); del old_cli['instance-deploy']
    new_cli = dict(rr.STEP_KEYS)
    with tmp() as t:
        d = full_packet(t, mutate=plan, verify=[]); pk = rr.load_packet(d)
        f = Fake(t, 'remote', 'member1'); f.allow_module = True; f.handed = []
        s = signer(f)
        approval, _ = rr.make_approval(s, pk.run_id, PUBS, rr.resolve_devices(s, pk.doc, 'core1'), release_id='e' * 64)
        f.updates_body = {'runId': pk.run_id, 'name': 'test run', 'createdAt': 'T0', 'devices': pk.doc['devices'], 'verify': [],
                          'publications': PUBS, 'record': pk.record, 'approval': approval}
        def hand_over(argv):
            f.handed.append(list(argv)); rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(new_cli)
            os.environ[rr.HANDED_OVER_ENV] = '1'
            try: return rr.main(argv, f)
            finally: os.environ.pop(rr.HANDED_OVER_ENV, None)
        f.hand_over = hand_over
        rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(old_cli)
        try: assert rr.main(['follow', '--auto'], f) == 0, f.said
        finally: rr.STEP_KEYS.clear(); rr.STEP_KEYS.update(new_cli)
        assert f.handed == [['follow', '--auto']] and f.events == ['update', 'instance-deploy'], (f.handed, f.events, f.said)
        receipt = json.loads((f.runs_dir / pk.run_id / 'receipt.json').read_text())
        assert receipt['state'] == 'done' and [s['verb'] for s in receipt['steps']] == ['update-apply', 'instance-deploy'], receipt

@test
def the_live_check_reads_the_isle_and_changes_nothing():
    def plan(doc):
        doc['devices'] = {'core1': [{'verb': 'store-install', 'app': 'unknown-app', 'version': '1', 'manifestSha256': MSHA},
                                    {'verb': 'instance-deploy', 'instance': 'mech', 'modules': ['m%d' % i for i in range(27)]}],
                          'member1': [{'verb': 'instance-deploy', 'instance': 'buildings', 'modules': ['islemesh']}],
                          'ghost': []}
    with tmp() as t:
        d = make_packet(t, mutate=plan, verify=[]); f = Fake(t)
        f.device_list[0]['capability_evidence'] = {'facts': {'resources.memory_available_mib': {'status': 'observed', 'value': 500}}}
        real = f.http
        def http(url, head=False):
            if url.endswith('/api/islemesh/catalog'):
                return 200, json.dumps({'ok': True, 'entries': [{'name': 'polari', 'instances': [
                    {'device': 'member2', 'domain': 'api.buildings.isle', 'doors': [{'name': 'frontend', 'domain': 'buildings.isle'}]}]}]}).encode()
            return real(url, head)
        f.http = http
        assert rr.main(['check', str(d)], f) == 0 and not any(l.startswith('live check') for l in f.said)    # without --live: the packet only
        f.said.clear()
        assert rr.main(['check', str(d), '--live'], f) == 1, f.said
        text = '\n'.join(l for l in f.said if 'PROBLEM' in l)
        assert 'ghost is not a device of this isle' in text, text
        assert 'core1 installs unknown-app, which the core does not know and this packet does not bring' in text, text
        assert 'member1 would put up api.buildings.isle, which member2 serves now' in text and 'buildings.isle, which member2' in text, text
        assert 'core1 reports 500 MiB of memory free; its instances may need %d MiB' % rr.instance_mib(range(27)) in text, text
        assert not f.events and not f.argv, (f.events, f.argv)                               # nothing ran
    assert set(rr.INSTANCE_MIB_BASED_ON) == {'document', 'where', 'source', 'assumptions', 'why_estimate', 'replace_with', 'statement'}

failed = [n for n, e in RESULTS if e]
print('\n%d passed, %d failed' % (len(RESULTS) - len(failed), len(failed)))
sys.exit(1 if failed else 0)
