"""Optional Tern Meter Sync. Only aggregate counters leave this device."""
import getpass
import hashlib
import http.client
import json
import math
import re
import secrets
import sqlite3
import sys
import tempfile
import time
import warnings
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit

PROVIDER = 'openai-codex'
CONFIG = Path.home() / '.tern-meter-sync/config.json'
COUNTERS = ('input', 'output', 'cache_read', 'cache_write', 'requests', 'unpriced')


class SyncError(Exception):
    pass


def connect(url):
    parsed = urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or parsed.path not in ('', '/')
            or parsed.query or parsed.fragment or '\\' in url):
        raise SyncError('地址无效')
    if parsed.scheme == 'https':
        return http.client.HTTPSConnection(parsed.netloc, timeout=3)
    if parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1'):
        return http.client.HTTPConnection(parsed.netloc, timeout=3)
    raise SyncError('需要 HTTPS 或本机隧道')


def request(conn, key, account, end, upload=None):
    # http.client never follows redirects with the bearer token.
    if not re.fullmatch('[A-Za-z0-9_-]{32,96}', key):
        raise SyncError('密钥格式错误')
    scope = dict(provider=PROVIDER, account=account, period_end=end)
    headers = {'Authorization': 'Bearer ' + key}
    if upload is None:
        conn.request('GET', '/v1/usage?' + urlencode(scope), headers=headers)
    else:
        headers['Content-Type'] = 'application/json'
        conn.request('POST', '/v1/sync', json.dumps(dict(scope, **upload)), headers)
    response = conn.getresponse()
    if response.status == 401:
        raise SyncError('密钥无效')
    if response.status == 409:
        raise SyncError('版本冲突')
    if response.status != 200:
        raise SyncError(f'HTTP {response.status}')
    result = json.loads(response.read(1024 * 1024))
    if not isinstance(result, dict) or any(result.get(k) != v for k, v in scope.items()):
        raise SyncError('响应不匹配')
    if upload and result.get('result') not in ('applied', 'unchanged'):
        raise SyncError('版本冲突')
    return result


def pair(url):
    with closing(connect(url)) as conn:
        warnings.simplefilter('error', getpass.GetPassWarning)
        key = getpass.getpass('同步密钥（不回显）：').strip()
        request(conn, key, 'pair-check', int(time.time() * 1000))
    CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=CONFIG.parent, mode='w', encoding='utf-8', delete=False)
    path = Path(tmp.name)
    try:
        with tmp:
            json.dump(dict(url=url, key=key), tmp)
        path.replace(CONFIG)
    finally:
        path.unlink(missing_ok=True)


def stage(db, scope, end, days):
    db.execute('CREATE TABLE IF NOT EXISTS identity (device TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS daily (
        scope TEXT, end INTEGER, day TEXT, revision INTEGER, payload TEXT, pending INTEGER,
        PRIMARY KEY(scope, end, day))''')
    with db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT device FROM identity').fetchone()
        if not row:
            row = (secrets.token_hex(16),)
            db.execute('INSERT INTO identity VALUES (?)', row)
        for day, *counts, cost in days:
            usage = dict(zip(COUNTERS, counts), cost_usd=round(cost, 6))
            db.execute('''INSERT INTO daily VALUES (?,?,?,1,?,1)
                ON CONFLICT(scope,end,day) DO UPDATE SET
                revision=revision+1,payload=excluded.payload,pending=1
                WHERE payload != excluded.payload''', (scope, end, day, json.dumps(usage)))
    return row[0]


def exchange(db, conn, key, account, scope, device, end):
    deadline = time.monotonic() + 5
    result = request(conn, key, account, end)
    # Reconcile against the server even after a lost reply or a server restore.
    remote = {s['date']: s for s in result['snapshots'] if s['device'] == device}
    rows = db.execute('''SELECT end,day,revision,payload,pending FROM daily
        WHERE scope=? AND (end=? OR pending=1) ORDER BY end DESC,day''', (scope, end)).fetchall()
    for period, day, revision, payload, pending in rows:
        usage = json.loads(payload)
        other = remote.get(day) if period == end else None
        if other and (other['revision'] > revision or
                      (other['revision'] == revision and other['usage'] != usage)):
            raise SyncError('版本冲突')
        if not other or other['revision'] < revision:
            if time.monotonic() >= deadline:
                raise SyncError('正在补传')
            upload = dict(device=device, date=day, revision=revision, usage=usage)
            reply = request(conn, key, account, period, upload)
            if period == end:
                result = reply
        if pending:
            with db:
                db.execute('''UPDATE daily SET pending=0 WHERE scope=? AND end=? AND day=?
                              AND revision=?''', (scope, period, day, revision))
    # The service total already includes this device. Never add it a second time.
    total = result['total']
    if (not isinstance(result['devices'], dict) or any(type(total[k]) is not int or total[k] < 0 for k in COUNTERS)
            or not math.isfinite(total['cost_usd']) or total['cost_usd'] < 0):
        raise SyncError('响应无效')
    return total, len(result['devices'])


NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, OverflowError)


def sync(meta, end, days):
    if not meta.get('accountId'):
        return None, '本机 · 缺少账号 ID'
    identity = [PROVIDER, meta['accountId'], meta.get('orgId') or '']
    account = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    try:
        config = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
        url, key = config['url'], config['key']
        scope = url + '/' + account
        with closing(sqlite3.connect(CONFIG.with_name('codex.sqlite'), timeout=1)) as db:
            device = stage(db, scope, end, days)
            with closing(connect(url)) as conn:
                total, n = exchange(db, conn, key, account, scope, device, end)
        return total, f'已同步 · {n} 台有用量' if n else '已同步 · 暂无用量'
    except SyncError as exc:
        return None, f'本机 · {exc}'
    except (sqlite3.Error, *NETWORK_ERRORS):
        return None, '本机 · 同步失败'


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('用法：sync.py https://你的同步域名 或 sync.py off')
    if sys.argv[1] == 'off':
        CONFIG.unlink(missing_ok=True)
        print('已关闭同步并移除本机密钥。')
    else:
        try:
            pair(sys.argv[1].rstrip('/'))
        except SyncError as exc:
            sys.exit(f'未配对：{exc}')
        except (*NETWORK_ERRORS, EOFError, getpass.GetPassWarning):
            sys.exit('未配对，请检查终端、服务地址和网络。')
        print('已验证密钥。下次刷新将同步本周期 Codex 用量。')
