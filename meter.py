"""Read OMP quota and count only this login's local, recorded Codex responses."""
import json
import os
import runpy
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

PROVIDER = 'openai-codex'
HOME = Path.home()
MANAGED = (Path(os.environ['LOCALAPPDATA']) / 'Tern/omp/bin/omp.exe' if os.name == 'nt'
           else HOME / 'Library/Application Support/Tern/omp/bin/omp')
OMP = str(MANAGED) if MANAGED.is_file() else 'omp'
SESSIONS = HOME / '.omp/agent/sessions'


def usage(*args):
    command = [OMP, 'usage', *args, '--provider', PROVIDER, '--json', '--no-extensions']
    if args:
        command.append('--redact')
    result = subprocess.run(command, capture_output=True, check=True, timeout=14)
    return json.loads(result.stdout)


def index_file(db, path, start, end, credential):
    # Incremental, newline-committed reads. Forks can repeat an entire conversation.
    stat = path.stat()
    if stat.st_mtime_ns // 1000000 < start:
        return
    key = (stat.st_dev, stat.st_ino)
    row = db.execute('SELECT pos, modified FROM files WHERE dev=? AND ino=?', key).fetchone()
    if row and row == (stat.st_size, stat.st_mtime_ns):
        return
    pos = row[0] if row and row[0] < stat.st_size else 0
    with path.open('rb') as source:
        source.seek(pos)
        for line in source:
            if not line.endswith(b'\n'):
                break
            pos += len(line)
            if b'openai-codex' not in line or b'"usage"' not in line:
                continue
            entry = json.loads(line)
            if entry.get('type') != 'message':
                continue
            m = entry['message']
            if (m.get('role') != 'assistant' or m.get('provider') != PROVIDER
                    or m.get('credentialId') != credential or not start <= m['timestamp'] < end):
                continue
            u = m.get('usage')
            if not u or not u.get('totalTokens'):
                continue
            # OMP prices each response at request time, including cache and service tier.
            cost = (u.get('cost') or {}).get('total')
            db.execute('INSERT OR IGNORE INTO counts VALUES (?,?,?,?,?,?,?,?)', (
                m.get('responseId') or entry['id'], u['totalTokens'], u['input'], u['output'],
                u.get('cacheRead', 0), u.get('cacheWrite', 0), cost if cost and cost > 0 else None,
                m['timestamp']))
    db.execute('INSERT OR REPLACE INTO files VALUES (?,?,?,?)', (*key, pos, stat.st_mtime_ns))


def compact_tokens(count):
    for unit in ('', 'K', 'M', 'B', 'T', 'P', 'E'):
        if count < 999.995:
            return f'{count:.2f}'.rstrip('0').rstrip('.') + unit
        count /= 1000


def recent_usage(db, first, until):
    # Convert each midnight separately: a local calendar day need not be 24 hours.
    days = []
    for i in range(7):
        day = first + timedelta(days=i)
        lo = int(day.timestamp() * 1000)
        hi = until if i == 6 else int((day + timedelta(days=1)).timestamp() * 1000)
        count, = db.execute('''
            SELECT COALESCE(SUM(total), 0) FROM counts
            WHERE ts >= ? AND ts < ?''', (lo, hi)).fetchone()
        token_text = f'{compact_tokens(count)} Token'
        days.append(dict(label='今' if i == 6 else '一二三四五六日'[day.weekday()],
                         title=f'{day:%m/%d} · {token_text}', value=count,
                         tone='accent' if i == 6 else 'muted'))
    return dict(days=days, today=token_text)


def tokens(root, cache, start, end, meta, now):
    credential = meta['credentialId']
    sync = None
    if (HOME / '.tern-meter-sync/config.json').is_file():
        sync = runpy.run_path(str(Path(__file__).with_name('sync.py')))
    if not root.is_dir() and not sync:
        return None
    first = datetime.fromtimestamp(now / 1000).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
    duration = end - start
    margin = sync['TOLERANCE_MS'] if sync else 0
    since = min(start - margin, int(first.timestamp() * 1000))
    until = min(end, now + 1)
    # Keep only offsets and counters, never prompts, completions, email or OAuth data.
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS period (start, end, credential)')
        db.execute('CREATE TABLE IF NOT EXISTS files (dev, ino, pos, modified, PRIMARY KEY(dev,ino))')
        db.execute('BEGIN IMMEDIATE')
        if db.execute('PRAGMA user_version').fetchone()[0] < 2:
            # Rebuild the derived index once: old rows have no response timestamp.
            db.execute('DELETE FROM period')
            db.execute('DROP TABLE IF EXISTS counts')
            db.execute('CREATE TABLE counts (id TEXT PRIMARY KEY, total, input, output, read, write, usd REAL, ts INTEGER)')
            db.execute('CREATE INDEX counts_ts ON counts(ts)')
            db.execute('PRAGMA user_version = 2')
        period = db.execute('SELECT * FROM period').fetchone()
        # Index a small margin once; clock jitter must not rescan every session.
        if (not period or period[0] > since or period[2] != credential
                or not end <= period[1] <= end + 4 * margin):
            for table in ('files', 'counts', 'period'):
                db.execute('DELETE FROM ' + table)
            period = (since - margin, end + 2 * margin, credential)
            db.execute('INSERT INTO period VALUES (?,?,?)', period)
        for path in root.rglob('*.jsonl'):
            if not path.is_symlink():
                index_file(db, path, period[0], period[1], credential)
        values = db.execute('''SELECT SUM(total), SUM(input), SUM(output), SUM(read), SUM(write),
                               COUNT(*), COUNT(*) - COUNT(usd), TOTAL(usd) FROM counts
                               WHERE ts >= ? AND ts < ?''', (start, until)).fetchone()
        totals = recent_usage(db, first, until)
        if sync:
            db.commit()  # Don't hold the local index write lock across HTTP requests.

            def days(anchor):
                totals['periodEnd'] = anchor
                return db.execute('''SELECT date(ts / 1000, 'unixepoch'), SUM(input), SUM(output),
                                     SUM(read), SUM(write), COUNT(*), COUNT(*) - COUNT(usd), TOTAL(usd)
                                     FROM counts WHERE ts >= ? AND ts < ? GROUP BY 1''',
                                  (anchor - duration, min(anchor, now + 1))).fetchall()

            remote, totals['sync'], totals['syncError'] = sync['sync'](meta, end, days)
            if remote is not None:
                counters = tuple(remote[k] for k in ('input', 'output', 'cache_read', 'cache_write'))
                values = (sum(counters), *counters, remote['requests'], remote['unpriced'], remote['cost_usd'])
    for key, value in zip(('total', 'input', 'output', 'read', 'write'), values):
        totals[key] = compact_tokens(value or 0)
    requests, totals['unpriced'], totals['usd'] = values[5:]
    totals['requests'] = f'{requests:,}'
    # Match OMP stats: cache reads as a fraction of cached + uncached input.
    inputs, reads = values[1] or 0, values[3] or 0
    totals['hitRate'] = f'{reads / (inputs + reads):.2%}' if inputs + reads else '—'
    return totals


def estimate_quota(totals, used):
    usd = totals['usd']
    if totals['unpriced']:
        return f'≥${usd:,.2f} / 缺价' if usd else '缺价 / —'
    if totals.get('syncError') or not usd or not 0 < used <= 1:
        return f'${usd:,.2f} / —'
    return f'${usd:,.2f} / ≈${usd / used:,.2f}'


def local_time(ms):
    return datetime.fromtimestamp(ms / 1000).strftime('%m/%d %H:%M')


def countdown(ms):
    mins = (ms + 59999) // 60000
    if mins >= 1440:
        return f'{mins // 1440}d{mins // 60 % 24}h'
    if mins >= 60:
        return f'{mins // 60}h{mins % 60}m'
    return f'{mins}m'


def relative_pace(used, elapsed, duration):
    """Compare consumption so far with the sustainable rate until reset."""
    if used >= 1:
        return '已用尽', 'error'
    if not 0 < elapsed < duration:
        return '—', 'muted'
    actual = used / elapsed
    sustainable = (1 - used) / (duration - elapsed)
    delta = round((actual / sustainable - 1) * 100)
    # Nerd Fonts: nf-fa-arrow_{right,down,up}.
    if delta == 0:
        return '\uf061 0%', 'muted'
    if delta < 0:
        return f'\uf063 {-delta}%', 'ok'
    return (f'\uf062 {delta}%' if delta < 10000 else '\uf062 >9999%'), 'error'


def weekly_reset(ms):
    local = datetime.fromtimestamp(ms / 1000)
    day = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[local.weekday()]
    return f'{day} {local:%H:%M}'


def expiry_ms(value):
    if isinstance(value, str):
        return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() * 1000)
    return value


READ_ERRORS = (OSError, subprocess.SubprocessError, ValueError)


def reset_bank(report, end, now):
    credential = report['metadata']['credentialId']
    count = report.get('resetCredits', {}).get('availableCount')
    if count == 0:
        return dict(bank='0 次', expiry='无', availability='暂无可用次数', reason='没有可兑换的重置次数')
    try:
        matches = [a for a in usage('reset')['accounts'] if a['provider'] == PROVIDER
                   and a['credentialId'] == credential and not a.get('error')]
    except READ_ERRORS:
        matches = []
    if len(matches) != 1:
        return dict(bank='未知' if count is None else f'{count} 次', expiry='未获取',
                    availability='暂不可用', reason='未能核对 Reset Bank，请刷新')
    account = matches[0]
    count = account['availableCount']
    available = account['redeemableCount']
    expiry = expiry_ms(account.get('soonestExpiry'))
    bank = dict(bank=f'{count} 次', expiry=local_time(expiry) if expiry else ('未提供' if count else '无'),
                availability=f'当前可用 {available} 次')
    if available > 0 and (not expiry or expiry > now):
        # Recheck the same login, period and bank when the confirmation arrives.
        bank['target'] = f'{credential}/{end}/{count}/{expiry or 0}/{account.get("nextCreditId", "")}'
    else:
        bank['reason'] = '当前无可用次数，未执行重置'
    return bank


def snapshot(redeem=None):
    payload = usage()
    reports = [r for r in payload['reports'] if r['provider'] == PROVIDER]
    if not reports and any(a['provider'] == PROVIDER for a in payload.get('accountsWithoutUsage', [])):
        return {'error': 'Codex 已登录，OMP 暂未提供额度'}
    if len(reports) != 1:
        return {'error': '需登录一个 Codex 账号' if not reports else '检测到多个账号，请在 OMP 中选择',
                'signedOut': True}
    report = reports[0]
    meta = report['metadata']
    credential = meta['credentialId']
    weekly = next((limit for limit in report['limits'] if limit['id'] in
                   (PROVIDER + ':primary', PROVIDER + ':secondary') and
                   limit.get('window', {}).get('id') == '7d'), None)
    if not weekly or not weekly['window'].get('resetsAt'):
        return {'error': '未获取周额度或重置时间'}
    window = weekly['window']
    end = window['resetsAt']
    start = end - window['durationMs']
    now = time.time_ns() // 1000000
    if not start <= now < end:
        return {'error': '额度周期已变更，请刷新'}
    bank = reset_bank(report, end, now)
    if redeem is not None:
        if not redeem or redeem != bank.get('target') or time.time_ns() // 1000000 >= end:
            return {'error': '账号、周期或次数已变化，未重置，请刷新'}
        # Only OMP handles credentials, chooses the Codex credit and fences duplicate spends.
        result = subprocess.run([OMP, 'usage', 'reset', f'openai-codex/{int(credential)}',
                                 '--no-extensions', '--redact'], capture_output=True, timeout=42)
        if result.returncode != 0:
            return {'error': '重置未确认，请先刷新核对，勿重复提交'}
        try:
            if (HOME / '.tern-meter-sync/config.json').is_file():
                runpy.run_path(str(Path(__file__).with_name('sync.py')))['remember_reset'](meta, end)
            fresh = snapshot()
        except (*READ_ERRORS, sqlite3.Error, KeyError, TypeError):
            fresh = {'error': '请刷新核对新周期'}
        fresh['notice'] = 'OMP 已确认重置成功'
        fresh.pop('target', None)
        fresh['reason'] = '请先刷新核对新周期'
        return fresh
    try:
        cache = Path(os.environ['TERN_PLUGIN_DATA']) / 'counts.sqlite'
        totals = tokens(SESSIONS, cache, start, end, meta, now)
        anchor = totals.get('periodEnd') if totals else None
        if anchor and anchor - window['durationMs'] <= now < anchor:
            end = anchor
            start = end - window['durationMs']
    except (OSError, sqlite3.Error, ValueError):
        totals = None
    used = weekly['amount']['usedFraction']
    pace, pace_tone = relative_pace(used, report['fetchedAt'] - start, end - start)
    percent = f'{used * 100:.1f}'.removesuffix('.0') + '%'
    plan = meta.get('planType', 'Codex')
    plan = 'Pro Lite' if plan == 'prolite' else plan.title()
    return dict(bank, tokens=totals, used=used, percent=percent, elapsed=(now - start) / (end - start),
                estimate=estimate_quota(totals, used) if totals else None,
                plan=plan, account=meta.get('email') or 'Codex',
                updated=datetime.fromtimestamp(report['fetchedAt'] / 1000).strftime('%H:%M') + ' 更新',
                reset=weekly_reset(end), resetAt=end, pace=pace, paceTone=pace_tone,
                summary=f'{percent}  {countdown(end - now)}',
                tone='error' if used >= .95 else 'warn' if used >= .8 else 'muted')


if __name__ == '__main__':
    runpy.run_path(str(Path(__file__).with_name('guard.py')))['run'](snapshot, redeem=snapshot)
