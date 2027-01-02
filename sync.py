"""Optional Tern Meter Sync. Only aggregate counters leave this device."""
import getpass
import hashlib
import http.client
import json
import math
import re
import secrets
import socket
import sqlite3
import ssl
import sys
import tempfile
import time
import warnings
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit

PROVIDER = 'openai-codex'
TOLERANCE_MS = 60_000
CONFIG = Path.home() / '.tern-meter-sync/config.json'
COUNTERS = ('input', 'output', 'cache_read', 'cache_write', 'requests', 'unpriced')


class SyncError(Exception):
    pass


class TransientError(SyncError):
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


def request(conn, key, account, end, upload=None, previous=None):
    # http.client never follows redirects with the bearer token.
    if not re.fullmatch('[A-Za-z0-9_-]{32,96}', key):
        raise SyncError('密钥格式错误')
    scope = dict(provider=PROVIDER, account=account, period_end=end)
    headers = {'Authorization': 'Bearer ' + key}
    if previous is not None:
        params = dict(scope, previous_period_end=previous)
        conn.request('POST', '/v1/usage?' + urlencode(params), headers=headers)
    elif upload is None:
        conn.request('GET', '/v1/usage?' + urlencode(scope), headers=headers)
    else:
        headers['Content-Type'] = 'application/json'
        conn.request('POST', '/v1/sync', json.dumps(dict(scope, **upload)), headers)
    response = conn.getresponse()
    if response.status == 401:
        raise SyncError('密钥无效')
    if response.status == 409:
        raise SyncError('版本冲突')
    if response.status in (408, 500, 502, 503, 504):
        raise TransientError(f'HTTP {response.status}')
    if response.status != 200:
        raise SyncError(f'HTTP {response.status}')
    result = json.loads(response.read(1024 * 1024))
    if not isinstance(result, dict) or any(result.get(k) != v for k, v in scope.items()):
        raise SyncError('响应不匹配')
    anchor = result.get('canonical_period_end', end)
    aliases = result.get('period_aliases', [])
    if (type(anchor) is not int or abs(anchor - end) > TOLERANCE_MS
            or not isinstance(aliases, list)
            or any(type(a) is not int or abs(a - anchor) > TOLERANCE_MS for a in aliases)):
        raise SyncError('周期响应不匹配')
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


def account_id(meta):
    identity = [PROVIDER, meta['accountId'], meta.get('orgId') or '']
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def remember_reset(meta, end):
    # Persist before re-reading OMP: the new window may not be available immediately.
    if not meta.get('accountId') or not CONFIG.is_file():
        return
    url = json.loads(CONFIG.read_text(encoding='utf-8-sig'))['url']
    with closing(sqlite3.connect(CONFIG.with_name('codex.sqlite'), timeout=1)) as db, db:
        initialize(db)
        db.execute('INSERT OR REPLACE INTO resets VALUES (?,0,?)', (url + '/' + account_id(meta), end))


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS identity (device TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS daily (
        scope TEXT, end INTEGER, day TEXT, revision INTEGER, payload TEXT, pending INTEGER,
        PRIMARY KEY(scope, end, day))''')
    db.execute('''CREATE TABLE IF NOT EXISTS periods (
        scope TEXT, observed INTEGER, anchor INTEGER, PRIMARY KEY(scope, observed))''')
    db.execute('''CREATE TABLE IF NOT EXISTS resets (
        scope TEXT, end INTEGER, previous INTEGER, PRIMARY KEY(scope, end))''')
    with db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT device FROM identity').fetchone()
        if not row:
            row = (secrets.token_hex(16),)
            db.execute('INSERT INTO identity VALUES (?)', row)
    return row[0]


def stage(db, scope, end, days, merged=False):
    with db:
        for day, *counts, cost in days:
            usage = dict(zip(COUNTERS, counts), cost_usd=round(cost, 6))
            if merged:
                existing = db.execute('SELECT payload FROM daily WHERE scope=? AND end=? AND day=?',
                                      (scope, end, day)).fetchone()
                if existing and json.loads(existing[0])['requests'] > usage['requests']:
                    continue
            db.execute('''INSERT INTO daily VALUES (?,?,?,1,?,1)
                ON CONFLICT(scope,end,day) DO UPDATE SET
                revision=revision+1,payload=excluded.payload,pending=1
                WHERE payload != excluded.payload''', (scope, end, day, json.dumps(usage)))


def known_end(db, scope, end):
    row = db.execute('SELECT anchor FROM periods WHERE scope=? AND observed=?', (scope, end)).fetchone()
    return row[0] if row else end


def reconcile(db, scope, observed, result, device):
    # Only fold keys confirmed by the server. Local proximity alone can cross a Reset Bank boundary.
    end = result.get('canonical_period_end', observed)
    aliases = set(result.get('period_aliases', ())) | {observed}
    aliases.discard(end)
    remote = {s['date']: s for s in result['snapshots'] if s['device'] == device}
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM periods WHERE scope=? AND observed=?', (scope, end))
        for alias in sorted(aliases):
            db.execute('''INSERT INTO periods VALUES (?,?,?) ON CONFLICT(scope,observed)
                          DO UPDATE SET anchor=excluded.anchor WHERE anchor!=excluded.anchor''', (scope, alias, end))
            db.execute('DELETE FROM last_sync WHERE scope=? AND end=?', (scope, alias))
            for day, rev, payload in db.execute('SELECT day,revision,payload FROM daily WHERE scope=? AND end=?',
                                                (scope, alias)).fetchall():
                other = db.execute('SELECT revision,payload FROM daily WHERE scope=? AND end=? AND day=?',
                                   (scope, end, day)).fetchone()
                if other:
                    if (json.loads(other[1])['requests'], other[0]) > (json.loads(payload)['requests'], rev):
                        payload = other[1]
                    rev = max(rev, other[0])
                db.execute('INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,1)', (scope, end, day, rev, payload))
            db.execute('DELETE FROM daily WHERE scope=? AND end=?', (scope, alias))
        db.execute('DELETE FROM resets WHERE scope=? AND end=?', (scope, observed))
    return end, remote, bool(aliases)


def exchange(db, conn, key, account, scope, device, observed, deadline, days=None):
    previous = db.execute('SELECT previous FROM resets WHERE scope=? AND end=?', (scope, observed)).fetchone()
    result = request(conn, key, account, observed, previous=previous[0] if previous else None)
    end, remote, merged = reconcile(db, scope, observed, result, device)
    if days is not None:
        stage(db, scope, end, days(end), merged)
    rows = db.execute('''SELECT day,revision,payload,pending FROM daily
        WHERE scope=? AND end=? ORDER BY day''', (scope, end)).fetchall()
    for day, revision, payload, pending in rows:
        usage = json.loads(payload)
        other = remote.get(day)
        if merged and other:
            # Revision sequences on opposite sides of a split were independent.
            if other['usage'] == usage and revision == other['revision'] and not pending:
                continue
            if other['usage']['requests'] > usage['requests'] or other['usage'] == usage:
                with db:
                    db.execute('UPDATE daily SET revision=?,payload=?,pending=0 WHERE scope=? AND end=? AND day=?',
                               (other['revision'], json.dumps(other['usage']), scope, end, day))
                continue
            if usage['requests'] > other['usage']['requests'] and revision <= other['revision']:
                revision = other['revision'] + 1
                with db:
                    db.execute('UPDATE daily SET revision=?,pending=1 WHERE scope=? AND end=? AND day=?',
                               (revision, scope, end, day))
        if other and (other['revision'] > revision or
                      (other['revision'] == revision and other['usage'] != usage)):
            raise SyncError('版本冲突')
        if not other or other['revision'] < revision:
            if time.monotonic() >= deadline:
                raise SyncError('正在补传')
            upload = dict(device=device, date=day, revision=revision, usage=usage)
            result = request(conn, key, account, end, upload)
            if result.get('canonical_period_end', end) != end:
                raise TransientError('周期已校准')
        if pending:
            with db:
                db.execute('''UPDATE daily SET pending=0 WHERE scope=? AND end=? AND day=?
                              AND revision=?''', (scope, end, day, revision))
    # The service total already includes this device. Never add it a second time.
    total = result['total']
    if not isinstance(result['devices'], dict) or not _valid_total(total):
        raise SyncError('响应无效')
    return end, total, len(result['devices'])


def _valid_total(total):
    return (isinstance(total, dict)
            and all(type(total.get(k)) is int and total[k] >= 0 for k in COUNTERS)
            and type(total.get('cost_usd')) in (int, float)
            and 0 <= total['cost_usd'] < math.inf)


NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, OverflowError)


def _sync_error(exc):
    # Never display raw exceptions: headers and response bodies can contain secrets.
    if isinstance(exc, SyncError):
        return exc
    if isinstance(exc, ssl.SSLCertVerificationError):
        return SyncError('证书验证失败')
    if isinstance(exc, ssl.SSLError):
        return SyncError('TLS 连接失败')
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return TransientError('网络超时')
    if isinstance(exc, socket.gaierror):
        return TransientError('域名解析失败')
    if isinstance(exc, (ConnectionError, http.client.IncompleteRead)):
        return TransientError('连接中断或被拒绝')
    if isinstance(exc, OSError):
        return TransientError('网络不可达')
    return SyncError('服务响应格式异常')


def _refresh(db, url, key, account, scope, device, end, days):
    # Re-read server revisions on a new connection: a lost POST reply need not mean a lost write.
    deadline = time.monotonic() + 8
    for attempt in range(2):
        try:
            with closing(connect(url)) as conn:
                # Drain older offline periods first so an alias cannot overwrite the current total.
                pending = db.execute('''SELECT end FROM resets WHERE scope=?
                    UNION SELECT DISTINCT end FROM daily WHERE scope=? AND pending=1 ORDER BY end''',
                                     (scope, scope)).fetchall()
                for (period,) in pending:
                    if period != end and period != known_end(db, scope, end):
                        if time.monotonic() >= deadline:
                            raise SyncError('正在补传')
                        exchange(db, conn, key, account, scope, device, period, deadline)
                return exchange(db, conn, key, account, scope, device, end, deadline, days)
        except (SyncError, *NETWORK_ERRORS) as exc:
            error = _sync_error(exc)
            if attempt:
                raise SyncError(f'{error}（已重试）') from None
            if not isinstance(error, TransientError) or time.monotonic() + 0.5 >= deadline:
                raise error from None
            time.sleep(0.5)


def sync(meta, end, days):
    if not meta.get('accountId'):
        return None, '本机', '缺少账号 ID'
    account = account_id(meta)
    try:
        config = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
        url, key = config['url'], config['key']
        if not isinstance(url, str) or not isinstance(key, str):
            return None, '本机', '配对配置无效'
    except (OSError, ValueError, KeyError, TypeError):
        return None, '本机', '无法读取配对配置'

    scope = url + '/' + account
    cached = None
    try:
        with closing(sqlite3.connect(CONFIG.with_name('codex.sqlite'), timeout=1)) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS last_sync (
                scope TEXT, end INTEGER, saved INTEGER, devices INTEGER, payload TEXT,
                PRIMARY KEY(scope, end))''')
            device = initialize(db)
            reset = db.execute('SELECT previous FROM resets WHERE scope=? AND end=0', (scope,)).fetchone()
            if reset:
                previous = reset[0]
                if end <= previous:
                    return None, '本机', '等待重置后的新周期'
                with db:
                    db.execute('DELETE FROM resets WHERE scope=? AND end=0', (scope,))
                    if end - previous <= 2 * TOLERANCE_MS:
                        db.execute('INSERT OR REPLACE INTO resets VALUES (?,?,?)', (scope, end, previous))
                    db.execute('DELETE FROM periods WHERE scope=? AND observed=?', (scope, end))
            daily = days if callable(days) else lambda _: days
            try:
                anchor, total, n = _refresh(db, url, key, account, scope, device, end, daily)
            except SyncError:
                anchor = known_end(db, scope, end)
                stage(db, scope, anchor, daily(anchor), merged=anchor != end)
                cached = db.execute('SELECT saved,devices,payload FROM last_sync WHERE scope=? AND end=?',
                                    (scope, anchor)).fetchone()
                raise
            with db:
                db.execute('INSERT OR REPLACE INTO last_sync VALUES (?,?,?,?,?)',
                           (scope, anchor, int(time.time()), n, json.dumps(total)))
        return total, f'已同步 · {n} 台有用量' if n else '已同步 · 暂无用量', None
    except SyncError as exc:
        reason = str(exc)
    except sqlite3.Error as exc:
        reason = '同步数据库忙' if 'locked' in str(exc) else '同步数据库异常'

    if cached:
        saved, n, payload = cached
        try:
            total = json.loads(payload)
            stamp = time.strftime('%m/%d %H:%M', time.localtime(saved))
        except (ValueError, TypeError, OverflowError, OSError):
            return None, '本机', '同步缓存损坏'
        if _valid_total(total):
            return total, f'缓存 · {n} 台 · {stamp}', reason
    return None, '本机', reason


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
