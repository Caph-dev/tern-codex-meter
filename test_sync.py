"""Run with python3 -I -B -X utf8 test_sync.py; no live credentials or network."""
from contextlib import closing
import json
from pathlib import Path
import runpy
import socket
import sqlite3
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / 'config.json'
        self.config.write_text(json.dumps({'url': 'https://test.invalid', 'key': 'x' * 32}))
        self.sync = runpy.run_path(str(Path(__file__).with_name('sync.py')))['sync']
        self.conn = Mock()
        self.connect = Mock(return_value=self.conn)
        self.sync.__globals__.update(CONFIG=self.config, connect=self.connect)
        sleep = patch('time.sleep')
        sleep.start()
        self.addCleanup(sleep.stop)
        self.account = {'accountId': 'a', 'orgId': 'org'}
        self.end = 1800000000000
        self.days = [('2027-01-14', 10, 5, 100, 0, 1, 0, 0.25)]
        self.total = dict(input=30, output=10, cache_read=200, cache_write=0,
                          requests=3, unpriced=0, cost_usd=0.75)

    def reply(self, snapshots=()):
        method, url, *body = self.conn.request.call_args.args
        if method == 'GET':
            scope = dict(parse_qsl(urlsplit(url).query))
            scope['period_end'] = int(scope['period_end'])
        else:
            scope = json.loads(body[0])
            scope['result'] = 'applied'
        response = Mock(status=200)
        response.read.return_value = json.dumps(dict(scope, snapshots=snapshots,
            devices={'first': {}, 'second': {}}, total=self.total)).encode()
        return response

    def test_lost_upload_reply_rechecks_revision_before_resending(self):
        uploaded = []

        def respond():
            method, _, *body = self.conn.request.call_args.args
            if method == 'POST':
                uploaded.append(json.loads(body[0]))
                raise ConnectionResetError()
            return self.reply(uploaded)

        self.conn.getresponse.side_effect = respond
        total, _, error = self.sync(self.account, self.end, self.days)
        self.assertIsNone(error)
        self.assertEqual(total, self.total)
        self.assertEqual(len(uploaded), 1)
        self.assertEqual(self.connect.call_count, 2)
        with closing(sqlite3.connect(self.config.with_name('codex.sqlite'))) as db:
            self.assertEqual(db.execute('SELECT pending FROM daily').fetchall(), [(0,)])

    def test_failure_preserves_last_good_total_until_recovery(self):
        self.conn.getresponse.side_effect = self.reply
        self.sync(self.account, self.end, [])
        for failure, reason, attempts in (
            (socket.timeout('private'), '网络超时', 2), (socket.gaierror(), '域名解析失败', 2),
            (Mock(status=503), 'HTTP 503', 2), (Mock(status=401), '密钥无效', 1),
            (Mock(status=409), '版本冲突', 1), (ssl.SSLCertVerificationError(), '证书验证失败', 1),
        ):
            with self.subTest(reason=reason):
                self.connect.reset_mock()
                self.conn.getresponse.side_effect = [failure] * attempts
                total, status, error = self.sync(self.account, self.end, self.days)
                self.assertEqual(total, self.total)
                self.assertIn('缓存 · 2 台', status)
                self.assertEqual(error, reason + ('（已重试）' if attempts == 2 else ''))
                self.assertEqual(self.connect.call_count, attempts)
        self.total['requests'] += 1
        self.conn.getresponse.side_effect = self.reply
        total, status, error = self.sync(self.account, self.end, self.days)
        self.assertEqual(self.conn.request.call_args.args[0], 'POST')
        self.assertEqual(total['requests'], 4)
        self.assertIn('已同步', status)
        self.assertIsNone(error)

    def test_split_history_uses_confirmed_period_and_rebases_offline_increase(self):
        early = self.end - 1000
        self.conn.getresponse.side_effect = socket.timeout()
        self.sync(self.account, early, self.days)
        newer = [('2027-01-14', 20, 8, 130, 0, 2, 0, 0.35)]
        self.sync(self.account, self.end, newer)
        with closing(sqlite3.connect(self.config.with_name('codex.sqlite'))) as db, db:
            device, = db.execute('SELECT device FROM identity').fetchone()
            db.execute('UPDATE daily SET revision=42 WHERE end=?', (early,))
            previous = json.loads(db.execute('SELECT payload FROM daily WHERE end=?', (early,)).fetchone()[0])
        snapshots = [dict(device=device, date='2027-01-14', revision=42, usage=previous)]
        uploads = []

        def respond():
            method, _, *body = self.conn.request.call_args.args
            if method == 'POST':
                data = json.loads(body[0])
                uploads.append(data)
                snapshots[0].update(usage=data['usage'], revision=data['revision'])
            response = self.reply(snapshots)
            response.read.return_value = json.dumps(dict(json.loads(response.read.return_value),
                canonical_period_end=early, period_aliases=[self.end])).encode()
            return response

        self.conn.getresponse.side_effect = respond
        days = Mock(return_value=newer)
        for end in (self.end, early, self.end):
            total, _, error = self.sync(self.account, end, days)
            self.assertIsNone(error)
            self.assertEqual(total, self.total)
            days.assert_called_with(early)
        self.assertEqual([(item['period_end'], item['revision'], item['usage']['requests']) for item in uploads],
                         [(early, 43, 2)])
        with closing(sqlite3.connect(self.config.with_name('codex.sqlite'))) as db:
            self.assertEqual(db.execute('SELECT end,revision,pending FROM daily').fetchall(), [(early, 43, 0)])
            self.assertEqual(db.execute('SELECT end FROM last_sync').fetchall(), [(early,)])
        self.conn.getresponse.side_effect = socket.timeout()
        total, status, _ = self.sync(self.account, self.end, newer)
        self.assertEqual(total, self.total)
        self.assertIn('缓存', status)

    def test_reset_survives_stale_omp_and_network_failure(self):
        self.sync.__globals__['remember_reset'](self.account, self.end)
        self.assertIn('等待重置', self.sync(self.account, self.end, [])[2])
        self.conn.request.assert_not_called()
        self.conn.getresponse.side_effect = socket.timeout()
        new_end = self.end + 30000
        self.sync(self.account, new_end, [])
        calls = []

        def respond():
            method, url = self.conn.request.call_args.args
            params = dict(parse_qsl(urlsplit(url).query))
            calls.append((method, params.get('previous_period_end')))
            params['period_end'] = int(params['period_end'])
            return Mock(status=200, read=Mock(return_value=json.dumps(dict(
                params, canonical_period_end=new_end, snapshots=[], devices={}, total=self.total)).encode()))

        self.conn.getresponse.side_effect = respond
        for _ in range(2):
            self.assertIsNone(self.sync(self.account, new_end, [])[2])
        self.assertEqual(calls, [('POST', str(self.end)), ('GET', None)])

    def test_rejects_unrelated_canonical_period(self):
        def respond():
            response = self.reply()
            response.read.return_value = json.dumps(dict(json.loads(response.read.return_value),
                canonical_period_end=self.end + 60001)).encode()
            return response

        self.conn.getresponse.side_effect = respond
        self.assertIn('周期响应不匹配', self.sync(self.account, self.end, self.days)[2])

    def test_no_cache_across_scopes_or_periods(self):
        self.conn.getresponse.side_effect = self.reply
        self.sync(self.account, self.end, [])
        self.conn.getresponse.side_effect = None
        self.conn.getresponse.return_value = Mock(status=401)
        for meta, end in [(dict(self.account, accountId='b'), self.end),
                          (dict(self.account, orgId='other'), self.end), (self.account, self.end + 1)]:
            self.assertEqual(self.sync(meta, end, []), (None, '本机', '密钥无效'))
        self.config.write_text(json.dumps({'url': 'https://other.invalid', 'key': 'x' * 32}))
        self.assertEqual(self.sync(self.account, self.end, []), (None, '本机', '密钥无效'))


if __name__ == '__main__':
    unittest.main()
