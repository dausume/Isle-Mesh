#!/usr/bin/env python3
"""Release work never starves the device: gentle.py (pacing, calm, priority), the image cache prune and the disk the
live check asks of each device."""
import hashlib, importlib.util, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ['ISLE_GENTLE'] = '1'
import gentle

def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file); module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module); return module

class Clock:
    def __init__(self): self.t, self.slept = 0.0, []
    def __call__(self): return self.t
    def sleep(self, s): self.slept.append(s); self.t += s

class Busy(unittest.TestCase):
    def test_a_quiet_device_is_not_busy(self):
        with patch.object(gentle, '_avg10', return_value=1.0), patch.object(gentle.os, 'getloadavg', return_value=(1.0, 1, 1)):
            self.assertIsNone(gentle.busy())

    def test_disk_memory_and_cpu_pressure_each_make_it_busy(self):
        values = {'/proc/pressure/io': 65.0, '/proc/pressure/memory': 0.0}
        with patch.object(gentle, '_avg10', side_effect=values.get), patch.object(gentle.os, 'getloadavg', return_value=(1.0, 1, 1)):
            self.assertIn('disk is busy (65', gentle.busy())
        values = {'/proc/pressure/io': 0.0, '/proc/pressure/memory': 40.0}
        with patch.object(gentle, '_avg10', side_effect=values.get), patch.object(gentle.os, 'getloadavg', return_value=(1.0, 1, 1)):
            self.assertIn('memory is short', gentle.busy())
        with patch.object(gentle, '_avg10', return_value=0.0), patch.object(gentle.os, 'getloadavg', return_value=(18.0, 1, 1)), \
                patch.object(gentle.os, 'cpu_count', return_value=6):
            self.assertIn('load 3.0 a CPU', gentle.busy())   # release 107 on isle-core: load 18 on 6 CPUs

    def test_no_pressure_files_means_only_the_load_counts(self):
        with patch.object(gentle, '_avg10', return_value=None), patch.object(gentle.os, 'getloadavg', return_value=(0.5, 1, 1)):
            self.assertIsNone(gentle.busy())

    def test_switched_off_it_is_never_busy(self):
        with patch.dict(os.environ, {'ISLE_GENTLE': '0'}), patch.object(gentle, '_avg10', return_value=99.0):
            self.assertIsNone(gentle.busy())

    def test_the_shell_question_exits_0_only_while_busy(self):
        quiet = subprocess.run([sys.executable, str(HERE / 'gentle.py'), 'busy'], env=dict(os.environ, ISLE_GENTLE='0'), capture_output=True)
        self.assertEqual(quiet.returncode, 1)

class Calm(unittest.TestCase):
    def test_it_waits_while_busy_and_says_why_once(self):
        c, said, answers = Clock(), [], iter(['the disk is busy', 'the disk is busy', None])
        with patch.object(gentle, 'busy', side_effect=lambda: next(answers)):
            waited = gentle.calm(say=said.append, sleep=c.sleep, clock=c)
        self.assertEqual(waited, 2 * gentle.PAUSE); self.assertEqual(len(said), 1); self.assertIn('calm down', said[0])

    def test_it_never_fails_it_goes_on_slowly_after_the_limit(self):
        c, said = Clock(), []
        with patch.object(gentle, 'busy', return_value='the disk is busy'):
            waited = gentle.calm(say=said.append, limit=60, sleep=c.sleep, clock=c)
        self.assertGreaterEqual(waited, 60); self.assertIn('going on slowly', said[-1])

class Pacing(unittest.TestCase):
    def test_bytes_move_at_the_capped_rate(self):
        c = Clock()
        with patch.dict(os.environ, {'ISLE_GENTLE_RATE_MIB': '10'}), patch.object(gentle, 'busy', return_value=None):
            p = gentle.Pacer(sleep=c.sleep, clock=c)
            for _ in range(10): p.tick(4 * 1024 * 1024)
        self.assertAlmostEqual(c.t, 4.0, places=3)   # 40 MiB at 10 MiB/s

    def test_a_busy_device_pauses_the_copy_and_the_rate_counts_again_after(self):
        c, answers = Clock(), iter(['busy', 'busy', None])
        with patch.dict(os.environ, {'ISLE_GENTLE_RATE_MIB': '1000'}), patch.object(gentle, 'busy', side_effect=lambda: next(answers, None)):
            p = gentle.Pacer(sleep=c.sleep, clock=c)
            p.tick(gentle.CHECK_EVERY)
        self.assertEqual(c.slept.count(gentle.PAUSE), 2); self.assertEqual(p.moved, 0)

    def test_a_pause_inside_a_copy_is_bounded(self):
        c = Clock()
        with patch.object(gentle, 'busy', return_value='busy'):
            gentle.Pacer(sleep=c.sleep, clock=c).tick(gentle.CHECK_EVERY)
        self.assertLessEqual(sum(s for s in c.slept if s == gentle.PAUSE), gentle.CHUNK_HOLD)

    def test_copy_and_hash_keep_every_byte(self):
        with tempfile.TemporaryDirectory() as t, patch.object(gentle, 'busy', return_value=None), patch.dict(os.environ, {'ISLE_GENTLE_RATE_MIB': '100000'}):
            src, dst = Path(t) / 'a', Path(t) / 'b'
            data = os.urandom(gentle.CHUNK * 3 + 12345); src.write_bytes(data)
            gentle.copy(src, dst)
            self.assertEqual(dst.read_bytes(), data)
            self.assertEqual(gentle.sha256_file(src), hashlib.sha256(data).hexdigest())

    def test_docker_load_is_fed_the_archive_on_stdin(self):
        fed = []
        class Proc:
            def __init__(self, argv, stdin=None, stdout=None): self.argv = argv; self.stdin = self
            def write(self, b): fed.append(b)
            def close(self): pass
            def wait(self): return 0
        with tempfile.TemporaryDirectory() as t, patch.object(gentle.subprocess, 'Popen', Proc), patch.object(gentle, 'busy', return_value=None), \
                patch.dict(os.environ, {'ISLE_GENTLE_RATE_MIB': '100000'}):
            archive = Path(t) / 'image.tar'; archive.write_bytes(b'x' * (gentle.CHUNK + 7))
            self.assertEqual(gentle.docker_load(archive), 0)
        self.assertEqual(b''.join(fed), b'x' * (gentle.CHUNK + 7))

    def test_switched_off_docker_load_is_the_plain_command(self):
        with patch.dict(os.environ, {'ISLE_GENTLE': '0'}), patch.object(gentle.subprocess, 'run') as run:
            run.return_value.returncode = 0
            gentle.docker_load('/x/image.tar')
        self.assertEqual(run.call_args[0][0], ['docker', 'load', '--input', '/x/image.tar'])

    def test_lowering_the_priority_never_raises(self):
        with patch.object(gentle.os, 'nice', side_effect=OSError):
            gentle.lower_priority()

class CachePrune(unittest.TestCase):
    def test_only_the_archives_this_release_names_stay(self):
        rr = load('runtime_reconcile_t', 'runtime_reconcile.py')
        with tempfile.TemporaryDirectory() as t:
            cache = Path(t)
            keep, old = 'a' * 64 + '.tar', 'b' * 64 + '.tar'
            for name in (keep, old, 'notes.txt', 'c' * 64 + '.tar.part'): (cache / name).write_bytes(b'.')
            rows = [{'container': 'prf-isle-backend', 'image': {'archive': {'sha256': 'a' * 64}}}]
            self.assertEqual(rr.prune_cache(rows, cache), [old])
            self.assertEqual(sorted(p.name for p in cache.iterdir()), sorted([keep, 'notes.txt', 'c' * 64 + '.tar.part']))

    def test_a_release_that_names_nothing_removes_nothing(self):
        rr = load('runtime_reconcile_t2', 'runtime_reconcile.py')
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / ('b' * 64 + '.tar')).write_bytes(b'.')
            self.assertEqual(rr.prune_cache([], t), [])

class MemberDisk(unittest.TestCase):
    def test_a_member_is_asked_only_for_what_it_receives(self):
        rr = load('release_run_t', 'release_run.py')
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / 'debs').mkdir(); (d / 'debs/cli.deb').write_bytes(b'd' * 100)
            (d / 'runtime/images').mkdir(parents=True); (d / 'runtime/images/core.tar').write_bytes(b'c' * 5000)
            (d / 'runtime/images/remote.tar').write_bytes(b'r' * 300)
            (d / 'runtime/manifest.json').write_text(json.dumps({'runtimes': {
                'core': [{'container': 'prf-isle-backend', 'image': {'archive': {'source': 'images/core.tar'}}}],
                'remote': [{'container': 'isle-remote-agent', 'image': {'archive': {'source': 'images/remote.tar'}}},
                           {'container': 'prf-x', 'image': {'archive': {'url': 'https://apt.isle/x.tar', 'sha256': 'e' * 64, 'size': 40}}}]}}))
            (d / 'images').mkdir(); (d / 'images/cad.tar').write_bytes(b'k' * 9000)
            (d / 'release.json').write_text(json.dumps({'name': 'cad-engines', 'images': [{'archive': {'source': 'images/cad.tar'}}]}))
            class Pk: pass
            pk = Pk(); pk.directory = d
            pk.publications = [{'kind': 'debs', 'dir': 'debs', 'files': ['cli.deb']}, {'kind': 'runtime', 'manifest': 'runtime/manifest.json'},
                               {'kind': 'catalog', 'app': 'cad-engines', 'path': 'release.json'}]
            update = [{'verb': 'update-apply', 'releaseId': 'published'}]
            self.assertEqual(rr.member_bytes(pk, update), 100 + 300 + 40)                 # no core image, no cad image
            self.assertEqual(rr.member_bytes(pk, update + [{'verb': 'store-install', 'app': 'cad-engines'}]), 440 + 9000)
            self.assertEqual(rr.member_bytes(pk, []), 0)

if __name__ == '__main__':
    unittest.main()
