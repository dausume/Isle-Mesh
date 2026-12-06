#!/usr/bin/env python3
"""isle devices retire: one machine out of the core's device list, with a look first.

Nothing here reads this machine, the network or the core: every input is a fixture.
"""
import json, sys, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import device_retire as dr

NOW = datetime(2026, 12, 6, 9, 0, 0, tzinfo=timezone.utc)


def device(name, **age):
    row = {'name': name, 'is_mock': False}
    if age: row['last_seen'] = (NOW - timedelta(**age)).isoformat()
    return row


class Done:
    def __init__(self, out='', code=0): self.stdout, self.returncode = out, code


class Core(dr.Io):
    """A core made of fixtures: a device list, and a door that retires a row of it."""
    def __init__(self, listing, here='desk-otter', answer=None, unreachable=(), keeps=False):
        self.listing, self.here, self.answer, self.unreachable, self.keeps = list(listing), here, answer, unreachable, keeps
        self.lines, self.calls, self.posted = [], [], []

    def now(self): return NOW
    def say(self, line=''): self.lines.extend(line.split('\n'))
    def this_device(self): return self.here
    def text(self): return '\n'.join(self.lines)

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        asked_itself = '--resolve' in cmd
        if cmd[-1].endswith('/api/islemesh/devices'):
            if 'devices' in self.unreachable: return Done('', 22)
            return Done(json.dumps({'devices': self.listing}))
        if cmd[-1].endswith('/api/islemesh/ingest/device'):
            if 'door' in self.unreachable or ('name' in self.unreachable and not asked_itself): return Done('', 6)
            body = json.loads(cmd[cmd.index('--data-binary') + 1])
            self.posted.append(body)
            if self.answer: return Done(self.answer)
            had = any(d['name'] == body['device'] for d in self.listing)
            if not self.keeps: self.listing = [d for d in self.listing if d['name'] != body['device']]
            return Done(json.dumps({'ok': True, 'retired': had}) + '\n200')
        raise AssertionError('not expected: %r' % (cmd,))


ISLE = [device('desk-otter', minutes=2), device('core-heron', minutes=3), device('old-name', days=40)]


class Look(unittest.TestCase):
    def test_without_yes_it_shows_the_row_and_changes_nothing(self):
        io = Core(ISLE)
        self.assertEqual(dr.main(io, ['old-name']), 0)
        self.assertEqual(io.posted, [])
        for part in ('old-name: in the device list of the isle, last heard from 40 days ago', 'Nothing was changed',
                     'isle devices retire old-name --yes', 'Receipts of its earlier reports stay'):
            self.assertIn(part, io.text())

    def test_a_name_the_isle_does_not_list_is_refused_with_the_names_it_lists(self):
        io = Core(ISLE)
        self.assertEqual(dr.main(io, ['old-nmae', '--yes']), 1)
        self.assertEqual(io.posted, [])
        self.assertIn('lists no machine named old-nmae. It lists: core-heron, desk-otter, old-name.', io.text())

    def test_this_machine_is_refused(self):
        io = Core(ISLE + [device('quiet-self', days=9)], here='quiet-self')
        self.assertEqual(dr.main(io, ['quiet-self', '--yes']), 1)
        self.assertEqual(io.posted, [])
        self.assertIn('quiet-self is this machine', io.text())

    def test_a_machine_that_is_on_is_refused(self):
        io = Core(ISLE)
        self.assertEqual(dr.main(io, ['core-heron', '--yes']), 1)
        self.assertEqual(io.posted, [])
        self.assertIn('core-heron is on (last heard from 3 minutes ago)', io.text())

    def test_a_row_that_does_not_say_when_can_be_retired_and_says_so(self):
        io = Core(ISLE + [device('no-date')])
        self.assertEqual(dr.main(io, ['no-date']), 0)
        self.assertIn('the core does not say when it last heard from it', io.text())

    def test_when_the_list_cannot_be_read_nothing_is_asked(self):
        io = Core(ISLE, unreachable=('devices',))
        self.assertEqual(dr.main(io, ['old-name', '--yes']), 1)
        self.assertEqual(io.posted, [])
        self.assertIn('cannot be read from this machine. Nothing was changed.', io.text())

    def test_usage(self):
        for argv in ([], ['--yes'], ['a', 'b'], ['--all'], ['two words'], ['x' * 254]):
            io = Core(ISLE)
            self.assertEqual(dr.main(io, argv), 2, argv)
            self.assertEqual((io.lines, io.calls), ([dr.USAGE], []))


class Retire(unittest.TestCase):
    def test_with_yes_it_asks_the_core_and_reads_the_list_back(self):
        io = Core(ISLE)
        self.assertEqual(dr.main(io, ['old-name', '--yes']), 0)
        self.assertEqual(io.posted, [{'device': 'old-name', 'retire': True}])
        self.assertEqual(sorted(d['name'] for d in io.listing), ['core-heron', 'desk-otter'])
        self.assertIn('old-name is retired: the core no longer lists it.', io.text())

    def test_it_asks_over_verified_tls_only(self):
        io = Core(ISLE); dr.main(io, ['old-name', '--yes'])
        for cmd in io.calls:
            self.assertIn('--cacert', cmd); self.assertNotIn('-k', cmd); self.assertNotIn('--insecure', cmd)
            self.assertTrue(cmd[-1].startswith('https://'))

    def test_the_core_asks_itself_when_its_name_does_not_resolve(self):
        io = Core(ISLE, unreachable=('name',))
        self.assertEqual(dr.main(io, ['old-name', '--yes']), 0)
        self.assertEqual(len(io.posted), 1)

    def test_a_core_that_cannot_be_reached_is_said_and_nothing_is_claimed(self):
        io = Core(ISLE, unreachable=('door',))
        self.assertEqual(dr.main(io, ['old-name', '--yes']), 1)
        self.assertIn('old-name was NOT retired: the core could not be reached from this machine.', io.text())

    def test_a_change_the_core_could_not_store_is_a_failure_with_its_words(self):
        io = Core(ISLE, answer=json.dumps({'ok': False, 'persisted': False, 'error': 'accepted in memory but not persisted: x'}) + '\n500')
        self.assertEqual(dr.main(io, ['old-name', '--yes']), 1)
        self.assertIn('was NOT retired: the core answered 500: accepted in memory but not persisted: x.', io.text())

    def test_an_answer_that_is_not_json_is_a_failure(self):
        io = Core(ISLE, answer='<html>bad gateway</html>\n502')
        self.assertEqual(dr.main(io, ['old-name', '--yes']), 1)
        self.assertIn('the core answered 502 with no words', io.text())

    def test_a_row_that_is_still_listed_afterwards_is_not_called_retired(self):
        io = Core(ISLE, keeps=True)
        self.assertEqual(dr.main(io, ['old-name', '--yes']), 1)
        self.assertIn('old-name is still in the device list', io.text())
        self.assertNotIn('is retired', io.text())


class Command(unittest.TestCase):
    def test_isle_devices_retire_reaches_this_script_and_the_help_names_it(self):
        text = (SCRIPTS / 'devices.sh').read_text()
        self.assertIn('retire)      exec python3 "$SCRIPT_DIR/device_retire.py" "$@" ;;', text)
        self.assertIn('isle devices retire <name> [--yes]', text)


if __name__ == '__main__':
    unittest.main()
