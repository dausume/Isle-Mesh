#!/usr/bin/env python3
"""A command the isle CLI on this machine does not have: what is said after it, and when.

Three parts: the words (command_missing.py, on fixtures), the lists of verbs in index.js held to their scripts, and
index.js itself run on a folder of stand-in scripts.  Nothing here asks the core or runs a real isle command.
"""
import json, os, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import command_missing as cm

INDEX = SCRIPTS.parent / 'index.js'
RELEASE_102 = {'id': 'a' * 64, 'publishedAt': '2026-12-05T18:00:00+00:00', 'bundles': {},
               'packages': [{'name': 'isle-mesh-cli', 'version': '0.1.222+release102'}, {'name': 'isle-app-store', 'version': '0.1.102+release102'}]}


class Done:
    def __init__(self, out='', code=0): self.stdout, self.returncode = out, code


class Machine(cm.Io):
    def __init__(self, package='isle-mesh-cli', version='0.1.222+release102', release=RELEASE_102):
        self.package, self.version, self.release, self.lines, self.calls = package, version, release, [], []
        self.index = Path('/usr/share/isle-mesh/isle-cli/index.js')

    def say(self, line=''): self.lines.append(line)

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[:2] == ['dpkg-query', '-S']:
            return Done('%s: %s\n' % (self.package, cmd[2])) if self.package else Done('', 1)
        if cmd[:2] == ['dpkg-query', '-W']: return Done(self.version)
        if cmd[0] == 'curl':
            return Done(json.dumps({'ok': True, 'release': self.release})) if self.release else Done('', 7)
        raise AssertionError('not expected: %r' % (cmd,))


def text(machine, *words): return '\n'.join(cm.note(machine, list(words)))


class Words(unittest.TestCase):
    def test_no_release_that_was_run_has_it(self):
        said = text(Machine(), 'storage', 'drive')
        self.assertIn("'isle storage drive' is not a command of the isle CLI on this machine.", said)
        self.assertIn('This machine: release 102 (isle-mesh-cli 0.1.222+release102).', said)
        self.assertIn('The isle:     release 102 is the newest release that was run.', said)
        self.assertIn('No release that was run on this isle has this command.', said)
        self.assertIn('isle release devices --table', said)
        self.assertNotIn('behind', said)

    def test_this_machine_is_behind(self):
        said = text(Machine(version='0.1.221+release101'), 'storage', 'drive')
        self.assertIn('This machine: release 101', said)
        self.assertIn('This machine is behind. If the command is new, release 102 brings it', said)
        self.assertNotIn('No release that was run', said)

    def test_the_core_has_the_combined_package(self):
        said = text(Machine(package='polari-complete-offline', version='0.1.102+release102'), 'zz')
        self.assertIn('This machine: release 102 (polari-complete-offline 0.1.102+release102).', said)
        self.assertIn('No release that was run', said)

    def test_run_from_a_source_folder(self):
        said = text(Machine(package=None), 'storage', 'drive')
        self.assertIn('runs from a source folder, not from an installed package', said)
        self.assertIn('release 102 is the newest release that was run', said)
        self.assertNotIn('No release that was run', said); self.assertNotIn('behind', said)

    def test_the_core_cannot_be_asked(self):
        said = text(Machine(release=None), 'storage', 'drive')
        self.assertIn('the release it is on cannot be read from this machine', said)
        self.assertIn('This machine: release 102', said)
        self.assertIn('isle release devices --table', said)

    def test_only_plain_words_are_repeated(self):
        said = text(Machine(), 'storage', '$(reboot)', 'drive', 'a', 'b')
        self.assertIn("'isle storage drive a'", said)
        self.assertNotIn('reboot', said)
        self.assertIn('That is not a command', text(Machine(), ';'))

    def test_asks_briefly_and_over_verified_tls(self):
        machine = Machine(); cm.note(machine, ['x'])
        curl = [c for c in machine.calls if c[0] == 'curl'][0]
        self.assertIn('--cacert', curl); self.assertNotIn('-k', curl)
        self.assertEqual(curl[curl.index('--max-time') + 1], str(cm.ASK_SECONDS))

    def test_a_package_name_or_version_that_is_not_one_reads_as_source(self):
        self.assertEqual(cm.own_package(Machine(package='diversion by x from')), (None, None))
        self.assertEqual(cm.own_package(Machine(version='not a version')), (None, None))


def table():
    """index.js's command table: {command: (script, verbs or None)}."""
    out = {}
    for name, body in re.findall(r"^  '?([a-z-]+)'?:\s*\{(.*?)\},$", INDEX.read_text(), re.S | re.M):
        script = re.search(r"script: '([^']+)'", body)
        if not script: continue
        verbs = re.search(r"verbs: \[(.*?)\]", body, re.S)
        out[name] = (script.group(1), re.findall(r"'([^']+)'", verbs.group(1)) if verbs else None)
    return out


def first_words(script):
    """The first words a group's script takes: the patterns of its first case statement (help and flags left out)."""
    lines = (SCRIPTS / script).read_text().split('\n')
    start = next(i for i, line in enumerate(lines) if re.match(r'case "\$\{?(1|verb)', line))
    words = set()
    for line in lines[start + 1:]:
        if line.startswith('esac'): break
        found = re.match(r'    ([a-z][a-z0-9|-]*)\)', line)
        if found: words.update(found.group(1).split('|'))
    return {w for w in words if w != 'help' and not w.startswith('-')}


class Lists(unittest.TestCase):
    """A list that misses a real verb would call it unknown after any failure of it: each list is its script's own."""
    def test_storage(self):
        fallback = set(re.findall(r"add_parser\('([a-z-]+)'", (SCRIPTS / 'storage_cli.py').read_text()))
        self.assertTrue({'list', 'status', 'verify'} <= fallback)
        self.assertEqual(set(table()['storage'][1]), first_words('storage.sh') | fallback)
        self.assertTrue({'drive', 'survey', 'partition', 'docker-root'} <= first_words('storage.sh'))

    def test_release_and_hotfix(self):
        self.assertEqual(set(table()['release'][1]), first_words('release.sh'))
        self.assertIn('devices', first_words('release.sh'))
        self.assertEqual(set(table()['hotfix'][1]), first_words('hotfix.sh'))

    def test_no_other_group_has_a_list_this_test_does_not_hold(self):
        self.assertEqual(sorted(name for name, (_script, verbs) in table().items() if verbs is not None), ['hotfix', 'release', 'storage'])
        self.assertGreater(len(table()), 40)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class Entry(unittest.TestCase):
    """index.js on stand-in scripts: each exits with $STUB_EXIT; the stand-in explanation writes down what it was given."""
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='isle-cli-test-')
        root = Path(cls.tmp) / 'isle-cli'
        (root / 'scripts').mkdir(parents=True)
        shutil.copy(INDEX, root / 'index.js')
        for script, _verbs in table().values():
            path = root / 'scripts' / script
            path.write_text('#!/bin/bash\nexit "${STUB_EXIT:-0}"\n'); path.chmod(0o755)
        (root / 'scripts' / 'command_missing.py').write_text(
            'import os, sys\nopen(os.environ["STUB_SEEN"], "a").write(" ".join(sys.argv[1:]) + "\\n")\nsys.exit(int(os.environ.get("STUB_NOTE_EXIT", "0")))\n')
        cls.index, cls.seen = root / 'index.js', Path(cls.tmp) / 'seen'

    @classmethod
    def tearDownClass(cls): shutil.rmtree(cls.tmp, ignore_errors=True)

    def isle(self, *words, code=0, note_code=0):
        self.seen.write_text('')
        env = dict(os.environ, STUB_EXIT=str(code), STUB_SEEN=str(self.seen), STUB_NOTE_EXIT=str(note_code))
        done = subprocess.run(['node', str(self.index), *words], capture_output=True, text=True, env=env, timeout=60)
        return done.returncode, self.seen.read_text().split('\n')[:-1]

    def test_a_command_that_is_not_in_the_table(self):
        self.assertEqual(self.isle('zz-nothing'), (1, ['zz-nothing']))

    def test_a_group_that_fails_on_a_word_outside_its_list(self):
        self.assertEqual(self.isle('storage', 'zz-nothing', 'more', code=2), (2, ['storage zz-nothing']))
        self.assertEqual(self.isle('release', 'zz-nothing', code=2), (2, ['release zz-nothing']))
        self.assertEqual(self.isle('hotfix', 'zz-nothing', code=1), (1, ['hotfix zz-nothing']))

    def test_a_verb_of_the_list_that_fails_is_only_its_own_failure(self):
        for words in (('storage', 'drive', 'list'), ('storage', 'list'), ('release', 'devices'), ('release', 'run', 'x'), ('hotfix', 'apply', 'x')):
            self.assertEqual(self.isle(*words, code=3), (3, []), words)

    def test_help_flags_and_no_word_are_not_called_unknown(self):
        for words in (('storage',), ('storage', 'help'), ('storage', '--help'), ('storage', '-h'), ('release', '--table')):
            self.assertEqual(self.isle(*words, code=2), (2, []), words)
        self.assertEqual(self.isle('--version')[1], [])

    def test_a_word_outside_the_list_that_works_is_left_alone(self):
        self.assertEqual(self.isle('storage', 'zz-nothing', code=0), (0, []))

    def test_a_group_without_a_list_says_only_what_its_script_says(self):
        self.assertEqual(self.isle('backup', 'zz-nothing', code=2), (2, []))
        self.assertEqual(self.isle('os', 'zz-nothing', code=2), (2, []))

    def test_the_explanation_never_changes_the_exit_code(self):
        self.assertEqual(self.isle('storage', 'zz-nothing', code=2, note_code=1), (2, ['storage zz-nothing']))
        self.assertEqual(self.isle('zz-nothing', note_code=1), (1, ['zz-nothing']))

    def test_help_still_works(self):
        self.assertEqual(self.isle('help'), (0, []))
        self.assertEqual(self.isle(), (0, []))


if __name__ == '__main__':
    unittest.main()
