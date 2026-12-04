#!/usr/bin/env python3
"""retired_roots.py: a wiped isle's root is found in every store by fingerprint (any name), removed, and refused again;
private keys are found in an isle state folder and shredded.  Real openssl certificates; stores in a temporary folder."""
import io
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import retired_roots as rr  # noqa: E402


def mint(folder, name):
    key, crt = folder / (name + '.key'), folder / (name + '.crt')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
                    '-keyout', str(key), '-out', str(crt), '-days', '2', '-subj', '/CN=' + name],
                   check=True, capture_output=True)
    return crt, key


class Places(rr.Places):
    def __init__(self, base):
        self.base = base
        self.retired = base / 'var/lib/isle-retired-roots/roots'
        self.bundle = base / 'etc/ssl/certs/ca-certificates.crt'
        self.sources = base / 'usr/local/share/ca-certificates'
        self.docker = base / 'etc/docker/certs.d'
        self.firefox = base / 'etc/firefox/policies'
        self.home = base / 'home/someone'
        self.nss = {}                                       # nickname -> pem bytes, one NSS database
        self.calls = []

    def homes(self): return [self.home]
    def is_root(self): return True

    def run(self, argv, **kw):
        self.calls.append(argv)
        if argv[0] == 'certutil':
            if argv[3:] == ['-L']:
                lines = ['', 'Certificate Nickname                                         Trust Attributes',
                         '                                                             SSL,S/MIME,JAR/XPI', '']
                lines += ['%-60s C,,' % nick for nick in self.nss]
                return subprocess.CompletedProcess(argv, 0, '\n'.join(lines).encode(), b'')
            if argv[3:5] == ['-L', '-n']:
                return subprocess.CompletedProcess(argv, 0, self.nss.get(argv[5], b''), b'')
            if argv[3:5] == ['-D', '-n']:
                self.nss.pop(argv[5], None); return subprocess.CompletedProcess(argv, 0, b'', b'')
        if argv[0] == 'update-ca-certificates':
            self.bundle.write_bytes(b''.join(p.read_bytes() for p in sorted(self.sources.rglob('*.crt'))))
            return subprocess.CompletedProcess(argv, 0, b'', b'')
        return super().run(argv, **kw)


class RetiredRoots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); base = Path(self.tmp.name)
        self.p = Places(base)
        self.old, self.old_key = mint(base, 'old-isle')
        self.new, _ = mint(base, 'new-isle')
        other, _ = mint(base, 'someone-elses')
        self.other = other
        for folder in (self.p.sources, self.p.docker / 'registry.isle', self.p.docker / 'apt.isle', self.p.firefox,
                       self.p.bundle.parent, self.p.home / '.pki/nssdb'):
            folder.mkdir(parents=True)
        (self.p.home / '.pki/nssdb/cert9.db').write_bytes(b'')
        (self.p.sources / 'isle-root.crt').write_bytes(self.old.read_bytes())
        (self.p.sources / 'renamed-copy.crt').write_bytes(self.old.read_bytes())       # the same root, another name
        (self.p.sources / 'unrelated.crt').write_bytes(other.read_bytes())
        (self.p.docker / 'registry.isle/ca.crt').write_bytes(self.old.read_bytes())
        (self.p.docker / 'apt.isle/ca.crt').write_bytes(self.new.read_bytes())
        (self.p.firefox / 'isle-root.crt').write_bytes(self.old.read_bytes())
        self.p.run(['update-ca-certificates'])
        self.p.nss = {'Isle Root CA': self.old.read_bytes(), 'Some Other Name': self.old.read_bytes(),
                      'Unrelated CA': other.read_bytes()}

    def tearDown(self): self.tmp.cleanup()

    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = rr.main(list(argv), self.p)
        return code, out.getvalue() + err.getvalue()

    def test_nothing_retired_nothing_found(self):
        self.assertEqual(rr.stores(self.p), [])
        self.assertEqual(self.call('check', str(self.old))[0], 0)

    def test_retire_find_everywhere_by_fingerprint_remove_and_refuse(self):
        self.assertEqual(self.call('retire', str(self.old))[0], 0)
        self.assertEqual(self.call('retire', str(self.old))[1].strip(), 'retired: already on the list')
        found = {(kind, str(where).replace(str(self.p.base), ''), nick) for kind, where, nick in rr.stores(self.p)}
        self.assertEqual(found, {
            ('system', '/etc/ssl/certs/ca-certificates.crt', 'bundle'),
            ('system-source', '/usr/local/share/ca-certificates/isle-root.crt', ''),
            ('system-source', '/usr/local/share/ca-certificates/renamed-copy.crt', ''),
            ('docker', '/etc/docker/certs.d/registry.isle/ca.crt', ''),
            ('firefox', '/etc/firefox/policies/isle-root.crt', ''),
            ('nss', '/home/someone/.pki/nssdb', 'Isle Root CA'),
            ('nss', '/home/someone/.pki/nssdb', 'Some Other Name')})
        code, text = self.call('stores')
        self.assertEqual(code, 1); self.assertIn('renamed-copy.crt', text)

        code, text = self.call('stores', '--remove')
        self.assertEqual(code, 0, text); self.assertIn('no store on this device trusts a retired root', text)
        self.assertEqual(sorted(self.p.nss), ['Unrelated CA'])                       # someone else's root stays
        self.assertTrue((self.p.sources / 'unrelated.crt').exists())
        self.assertEqual((self.p.docker / 'apt.isle/ca.crt').read_bytes(), self.new.read_bytes())
        self.assertFalse((self.p.docker / 'registry.isle').exists())
        self.assertIn(self.other.read_bytes().strip(), self.p.bundle.read_bytes())

        code, text = self.call('check', str(self.old))
        self.assertEqual(code, 1); self.assertIn('never trusted here again', text)
        self.assertEqual(self.call('check', str(self.new))[0], 0)                    # a new isle's root is fine

    def test_trust_sh_refuses_a_retired_root(self):
        self.call('retire', str(self.old))
        script = 'source <(sed -n "/^fp_of()/p;/^RETIRED_ROOTS=/,/^}$/p;/^valid_root()/,/^}$/p" %s); ' \
                 'fail(){ echo "$*"; }; valid_root "$1"' % (HERE / 'trust.sh')
        env = dict(ISLE_RETIRED_ROOTS=str(self.p.retired), PATH='/usr/bin:/bin')
        refused = subprocess.run(['bash', '-c', script, 'x', str(self.old)], capture_output=True, text=True, env=env)
        self.assertEqual(refused.returncode, 1); self.assertIn('wiped on this device', refused.stdout)

    def test_keys_found_and_shredded(self):
        state = self.p.base / 'etc/isle-mesh'
        for rel, data in (('ca/root_ca_key', b'x'), ('ca/isle-root.crt', self.old.read_bytes()),
                          ('ca/signing/intermediate_ca.crt', b'cert'), ('ca/signing/password', b'pw'),
                          ('enrollment/token.json', b'{}'), ('release-approval/approver.pub', b'pub'),
                          ('agent/ssl/keys/x.isle.key', self.old_key.read_bytes()),
                          ('agent/registry.json', b'{}')):
            (state / rel).parent.mkdir(parents=True, exist_ok=True); (state / rel).write_bytes(data)
        found = {str(p.relative_to(state)) for p in rr.keys(state)}
        self.assertEqual(found, {'ca/root_ca_key', 'ca/signing/intermediate_ca.crt', 'ca/signing/password',
                                 'enrollment/token.json', 'release-approval/approver.pub', 'agent/ssl/keys/x.isle.key'})
        code, text = self.call('shred', str(state))
        self.assertEqual(code, 0, text); self.assertIn('shredded 6', text)
        self.assertEqual(rr.keys(state), [])
        self.assertTrue((state / 'ca/isle-root.crt').exists()); self.assertTrue((state / 'agent/registry.json').exists())


if __name__ == '__main__':
    unittest.main()
