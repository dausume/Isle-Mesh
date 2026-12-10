#!/usr/bin/env python3
"""Isolated regressions for topology_report.py: no Docker, no network, no host state."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import topology_report as tr

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
API = 'https://api.polari.isle'


def docker(lines, stacks='', code=0):
    def runner(args, timeout=15):
        if args[:2] == ['docker', 'ps']:
            return code, '\n'.join(lines), ''
        return 0, stacks, ''
    return runner


RUNNING = ['prf-isle-backend\trunning\tpolari-framework/prf-backend:x\tbackend\tUp 3 minutes',
           'board-engines\trunning\tprf-board-engines:trixie\tboard-engines\tUp 2 hours (healthy)']


class Report(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.state = Path(self.d.name) / 'topology-report.json'
        self.posts = []

    def poster(self, ok=True, code=0, http='200'):
        def p(api, body):
            self.posts.append((api, json.loads(body)))
            return ok, code, http, '' if ok else 'refused'
        return p

    def go(self, lines=RUNNING, now=T0, env=None, poster=None, argv=None, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = tr.main(argv or ['--publish', API, '--periodic'], env=env or {}, runner=docker(lines, code=code),
                         poster=poster or self.poster(), state=self.state, now=now, device='econ-core')
        return rc, out.getvalue() + err.getvalue()

    def test_first_settled_run_posts_the_observation_under_the_device_name(self):
        rc, said = self.go()
        self.assertEqual(rc, 0)
        api, body = self.posts[0]
        self.assertEqual(api, API)
        self.assertEqual(body['node'], 'econ-core')
        self.assertEqual([s['name'] for s in body['services']], ['board-engines', 'prf-isle-backend'])
        self.assertEqual(body['services'][1]['service'], 'backend')
        self.assertEqual(body['source'], 'isle topology report')
        self.assertIn('accepted', said)

    def test_same_containers_again_post_nothing_until_the_heartbeat(self):
        self.go()
        self.go(now=T0 + timedelta(minutes=2))
        self.go(now=T0 + timedelta(hours=5, minutes=59))
        self.assertEqual(len(self.posts), 1)
        rc, said = self.go(now=T0 + timedelta(hours=6))
        self.assertEqual(len(self.posts), 2)
        self.assertIn('heartbeat', said)

    def test_a_change_posts_at_once(self):
        self.go()
        self.go(lines=RUNNING[:1], now=T0 + timedelta(minutes=2))
        self.assertEqual(len(self.posts), 2)

    def test_after_an_update_it_waits_until_the_containers_have_settled(self):
        starting = [RUNNING[0].replace('running', 'restarting'), RUNNING[1]]
        health = [RUNNING[0].replace('Up 3 minutes', 'Up 5 seconds (health: starting)'), RUNNING[1]]
        for lines in (starting, health):
            rc, said = self.go(lines=lines)
            self.assertEqual(rc, 0)
            self.assertIn('waiting for 1 container', said)
        self.assertEqual(self.posts, [])
        self.go(now=T0 + timedelta(minutes=2))
        self.assertEqual(len(self.posts), 1)

    def test_a_refused_post_keeps_no_record_so_the_next_run_posts_again(self):
        rc, said = self.go(poster=self.poster(ok=False, code=22, http='503'))
        self.assertEqual(rc, 0)                                   # periodic: a 5xx is transient
        self.assertFalse(self.state.exists())
        self.go(now=T0 + timedelta(minutes=2))
        self.assertEqual(len(self.posts), 2)

    def test_a_refusal_that_is_not_transient_fails_the_run(self):
        rc, _ = self.go(poster=self.poster(ok=False, code=22, http='403'))
        self.assertEqual(rc, 1)
        rc, _ = self.go(poster=self.poster(ok=False, code=60, http='000'), argv=['--publish', API, '--periodic'])
        self.assertEqual(rc, 1)                                   # a TLS failure is never skipped

    def test_knobs(self):
        rc, said = self.go(env={'ISLE_TOPOLOGY_REPORT': 'off'})
        self.assertEqual((rc, self.posts), (0, []))
        self.go(env={'ISLE_TOPOLOGY_REPORT_MAX_AGE_S': '0'})
        self.go(env={'ISLE_TOPOLOGY_REPORT_MAX_AGE_S': '0'}, now=T0 + timedelta(minutes=2))
        self.assertEqual(len(self.posts), 2)

    def test_docker_not_answering_posts_nothing(self):
        rc, said = self.go(code=1)
        self.assertEqual((rc, self.posts), (0, []))
        rc, _ = self.go(code=1, argv=['--publish', API])
        self.assertEqual(rc, 1)

    def test_only_an_https_isle_origin_is_accepted(self):
        for bad in ('http://api.polari.isle', 'https://example.com', 'https://api.polari.isle/x'):
            with self.assertRaises(SystemExit):
                self.go(argv=['--publish', bad])

    def test_curl_never_bypasses_tls(self):
        seen = {}

        class R:
            returncode, stdout, stderr = 0, '{"ok": true}\n200', ''

        def fake(args, **kw):
            seen['args'] = args
            return R()
        ok, *_ = tr.post(API, '{}', runner=fake)
        self.assertTrue(ok)
        self.assertNotIn('-k', seen['args'])
        self.assertNotIn('--insecure', seen['args'])
        self.assertEqual(seen['args'][-1], API + '/api/topology/observe')


if __name__ == '__main__':
    unittest.main(verbosity=1)
