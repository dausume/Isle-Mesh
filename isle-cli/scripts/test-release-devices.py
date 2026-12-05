#!/usr/bin/env python3
"""isle release devices: the published release beside what every machine reported.

Nothing here reads this machine, the network or the core: every input is a fixture.  Addresses are documentation ones.
"""
import json, sys, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import release_devices as rd

NOW = datetime(2026, 12, 5, 19, 0, 0, tzinfo=timezone.utc)
CLI_NEW, STORE_NEW, SHELL = '0.1.222+release102', '0.1.102+release102', '0.1.50+release86'
RELEASE = {'id': 'a' * 64, 'publishedAt': '2026-12-05T18:00:00.123456+00:00',
           'packages': [{'name': 'isle-app-store', 'version': STORE_NEW}, {'name': 'isle-mesh-cli', 'version': CLI_NEW},
                        {'name': 'polari-shell-core', 'version': SHELL}],
           'bundles': {'polari-complete-offline': {'name': 'polari-complete-offline', 'version': STORE_NEW, 'sha256': 'b' * 64}}}
MEMBER = {'isle-mesh-cli': CLI_NEW, 'isle-app-store': STORE_NEW, 'polari-shell-core': SHELL}
OLD_MEMBER = {'isle-mesh-cli': '0.1.221+release101', 'isle-app-store': '0.1.101+release101', 'polari-shell-core': SHELL}


def device(name, packages=MEMBER, minutes=2, **more):
    row = {'name': name, 'is_mock': False, 'agent_address': '192.0.2.10'}
    if packages is not None:
        row['capability_evidence'] = {'facts': {rd.FACT: {'status': 'observed', 'value': json.dumps(packages),
                                                           'observed_at': (NOW - timedelta(minutes=minutes)).isoformat()}}}
    row.update(more)
    return row


class Done:
    def __init__(self, out='', code=0): self.stdout, self.returncode = out, code


class Core(rd.Io):
    """A core made of fixtures: what it answers for the release and for the device list."""
    def __init__(self, release=RELEASE, listing=(), fail=()):
        self.release, self.listing, self.fail, self.lines, self.calls = release, list(listing), fail, [], []

    def now(self): return NOW
    def say(self, line=''): self.lines.extend(line.split('\n'))

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        for part in ('updates', 'devices'):
            if cmd[-1].endswith('/api/islemesh/' + part):
                if part in self.fail: return Done('', 22)
                return Done(json.dumps({'ok': True, 'release': self.release} if part == 'updates' else {'devices': self.listing}))
        raise AssertionError('not expected: %r' % (cmd,))


def published(): return rd.published(Core())


def states(listing): return {r['device']: r['state'] for r in rd.rows(listing, published(), NOW)}


class Published(unittest.TestCase):
    def test_reads_packages_bundles_and_the_release_number(self):
        found = published()
        self.assertEqual(found['release'], 102)
        self.assertEqual(found['packages']['isle-mesh-cli'], CLI_NEW)
        self.assertEqual(found['bundles'], {'polari-complete-offline': STORE_NEW})
        self.assertTrue(found['publishedAt'].startswith('2026-12-05T18:00'))

    def test_asks_over_verified_tls_only(self):
        io = Core(); rd.published(io)
        cmd = io.calls[0]
        self.assertIn('--cacert', cmd); self.assertNotIn('-k', cmd); self.assertNotIn('--insecure', cmd)
        self.assertTrue(cmd[-1].startswith('https://'))

    def test_the_core_asks_itself_when_the_name_does_not_resolve(self):
        class Twice(Core):
            def run(self, cmd, **kw):
                if '--resolve' not in cmd: self.calls.append(cmd); return Done('', 6)
                return super().run(cmd, **kw)
        io = Twice(); self.assertEqual(rd.published(io)['release'], 102); self.assertEqual(len(io.calls), 2)

    def test_refuses_what_is_not_a_release(self):
        bad_name = dict(RELEASE, packages=[{'name': 'x; rm', 'version': '1'}])
        bad_version = dict(RELEASE, packages=[{'name': 'isle-mesh-cli', 'version': 'one two'}])
        for release in (None, [], {}, dict(RELEASE, packages=[]), dict(RELEASE, packages='x'), bad_name, bad_version, dict(RELEASE, bundles=[1])):
            with self.assertRaises(ValueError, msg=repr(release)[:60]): rd.published(Core(release=release))
        with self.assertRaises(ValueError): rd.published(Core(fail=('updates',)))

    def test_release_number(self):
        self.assertEqual(rd.release_number('0.1.222+release102'), 102)
        for version in ('0.1.198+framework5', '0.1.0', '', None, 5, '1+release102x'): self.assertIsNone(rd.release_number(version))


class Rows(unittest.TestCase):
    def test_a_member_and_a_core_with_the_published_release_are_current(self):
        found = rd.rows([device('pol-core'), device('isle-core', {'polari-complete-offline': STORE_NEW})], published(), NOW)
        self.assertEqual([(r['device'], r['state'], r['release'], r['cliPackage']) for r in found],
                         [('isle-core', 'current', 102, 'polari-complete-offline'), ('pol-core', 'current', 102, 'isle-mesh-cli')])
        self.assertTrue(rd.same_commands(found))
        self.assertEqual(found[0]['reportedSecondsAgo'], 120)

    def test_behind_ahead_and_differs(self):
        newer = dict(MEMBER, **{'isle-mesh-cli': '0.1.223+release103'})
        no_shell = {k: v for k, v in MEMBER.items() if k != 'polari-shell-core'}
        listing = [device('a-behind', OLD_MEMBER), device('b-ahead', newer), device('c-differs', no_shell),
                   device('d-core-behind', {'polari-complete-offline': '0.1.101+release101'})]
        found = rd.rows(listing, published(), NOW)
        self.assertEqual([r['state'] for r in found], ['behind', 'ahead', 'differs', 'behind'])
        self.assertEqual(found[0]['differences'][0], {'package': 'isle-app-store', 'installed': '0.1.101+release101', 'published': STORE_NEW})
        self.assertEqual(found[2]['differences'], [{'package': 'polari-shell-core', 'installed': None, 'published': SHELL}])
        self.assertEqual([d['package'] for d in found[3]['differences']], ['polari-complete-offline'])
        self.assertFalse(rd.same_commands(found))

    def test_quiet_and_away_go_by_the_age_of_the_report(self):
        self.assertEqual(states([device('a', minutes=59), device('b', minutes=61), device('c', minutes=7 * 24 * 60 - 1), device('d', minutes=7 * 24 * 60 + 1)]),
                         {'a': 'current', 'b': 'quiet', 'c': 'quiet', 'd': 'away'})

    def test_an_away_machine_is_not_counted_and_a_quiet_one_is(self):
        self.assertTrue(rd.same_commands(rd.rows([device('a'), device('gone', OLD_MEMBER, minutes=30 * 24 * 60)], published(), NOW)))
        self.assertFalse(rd.same_commands(rd.rows([device('a'), device('b', minutes=90)], published(), NOW)))
        self.assertFalse(rd.same_commands(rd.rows([device('gone', minutes=30 * 24 * 60)], published(), NOW)))
        self.assertFalse(rd.same_commands([]))

    def test_what_another_machine_wrote_is_checked(self):
        def with_fact(name, fact): return {'name': name, 'capability_evidence': {'facts': {rd.FACT: fact}}}
        at = NOW.isoformat()
        listing = [device('none', None), {'name': 'no-facts', 'capability_evidence': 'x'},
                   with_fact('error', {'status': 'error', 'observed_at': at}),
                   with_fact('not-json', {'status': 'observed', 'value': '{', 'observed_at': at}),
                   with_fact('a-list', {'status': 'observed', 'value': '[]', 'observed_at': at}),
                   with_fact('bad-version', {'status': 'observed', 'value': json.dumps({'isle-mesh-cli': 'x y'}), 'observed_at': at}),
                   with_fact('no-time', {'status': 'observed', 'value': json.dumps(MEMBER)}),
                   with_fact('no-zone', {'status': 'observed', 'value': json.dumps(MEMBER), 'observed_at': '2026-12-05T19:00:00'})]
        self.assertEqual(set(states(listing).values()), {'not reported'})
        self.assertEqual(len(states(listing)), len(listing))

    def test_mocks_and_names_that_are_not_device_names_are_left_out(self):
        self.assertEqual(states([device('ok'), device('mock', is_mock=True), device('Bad Name'), device(''), {'name': 7}]), {'ok': 'current'})

    def test_a_report_from_the_future_counts_as_now(self):
        self.assertEqual(rd.rows([device('a', minutes=-5)], published(), NOW)[0]['reportedSecondsAgo'], 0)


class Command(unittest.TestCase):
    def test_table_all_current(self):
        io = Core(listing=[device('pol-core'), device('isle-core', {'polari-complete-offline': STORE_NEW}), device('old-box', OLD_MEMBER, minutes=30 * 24 * 60)])
        self.assertEqual(rd.main(io, ['--table']), 0)
        text = '\n'.join(io.lines)
        self.assertIn('The isle is on release 102, published 2026-12-05 18:00 UTC.', text)
        self.assertIn('the same isle commands on each', text)
        self.assertIn('Not counted, not heard from for over 7 days: old-box.', text)
        self.assertNotIn('192.0.2.10', text)

    def test_table_names_the_machine_that_is_behind_and_the_package(self):
        io = Core(listing=[device('pol-core'), device('econ-core', OLD_MEMBER)])
        self.assertEqual(rd.main(io, ['--table']), 1)
        text = '\n'.join(io.lines)
        self.assertIn('econ-core: isle-mesh-cli is 0.1.221+release101, the release has ' + CLI_NEW, text)
        self.assertIn('Behind: econ-core.', text)
        self.assertNotIn('the same isle commands', text)

    def test_json(self):
        io = Core(listing=[device('pol-core')])
        self.assertEqual(rd.main(io, []), 0)
        body = json.loads(io.lines[0])
        self.assertEqual((body['ok'], body['readOnly'], body['operation'], body['result']['sameCommands']), (True, True, 'release.devices', True))
        self.assertEqual(body['result']['devices'][0]['state'], 'current')
        self.assertEqual(body['result']['published']['release'], 102)

    def test_what_cannot_be_read_is_said_and_fails(self):
        for fail in ('updates', 'devices'):
            io = Core(listing=[device('pol-core')], fail=(fail,))
            self.assertEqual(rd.main(io, ['--table']), 1)
            self.assertIn('cannot be read from this machine', io.lines[0])
            io = Core(listing=[device('pol-core')], fail=(fail,))
            self.assertEqual(rd.main(io, []), 1)
            self.assertFalse(json.loads(io.lines[0])['ok'])

    def test_no_machine_and_usage(self):
        io = Core()
        self.assertEqual(rd.main(io, ['--table']), 1)
        self.assertIn('no machine', '\n'.join(io.lines))
        io = Core()
        self.assertEqual(rd.main(io, ['--table', 'extra']), 2)
        self.assertEqual(io.lines, [rd.USAGE]); self.assertEqual(io.calls, [])

    def test_the_verb_is_routed(self):
        text = (SCRIPTS / 'release.sh').read_text()
        self.assertIn('devices) shift; exec python3 "$DIR/release_devices.py" "$@" ;;', text)


if __name__ == '__main__':
    unittest.main()
