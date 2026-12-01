#!/usr/bin/env python3
"""Hours from Claude Code transcripts. Spec: docs/design.md.

Usage: timelog.py hook | draft [SINCE] | prompts DAY PROJECT | test
"""
import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from itertools import groupby
from pathlib import Path

ROOT = Path(os.environ.get('TIMELOG_ROOT') or Path.home() / 'projects')
DATA = Path(os.environ.get('TIMELOG_DATA') or ROOT / 'timelog-data')
CSV = DATA / 'timelog.csv'
MARKER = DATA / '.confirmed'
TRANSCRIPTS = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
GAP = dt.timedelta(minutes=20)


def intervals(stamps):
    """Active intervals of one session: consecutive stamps more than 0 and at most GAP apart."""
    s = sorted(stamps)
    return [(a, b) for a, b in zip(s, s[1:]) if dt.timedelta(0) < b - a <= GAP]


INJECTED = ('This session is being continued', '<task-notification', '<local-command',
            '<system-reminder', '<artifact-content', '<bash-stdout', '<bash-stderr')


def human(r):
    """The text of a message the user typed (a command included); None for one the harness or a
    peer injected."""
    content = (r.get('message') or {}).get('content') if r.get('type') == 'user' else None
    if 'origin' in r:
        origin = r['origin'] if isinstance(r['origin'], dict) else {}
        if origin.get('kind') != 'human':
            return None
        if isinstance(content, list):  # a prompt with a pasted image
            return ' '.join(str(b.get('text') or '') for b in content
                            if isinstance(b, dict) and b.get('type') == 'text')
        return content if isinstance(content, str) else None
    # transcripts written before `origin` existed
    if not isinstance(content, str) or r.get('isMeta') or content.startswith(INJECTED):
        return None
    return content


def attended(s, said=None):
    """The session's stamps in runs (stamps at most GAP apart) that hold a user action: a
    message, a permission the user granted, an answer to Claude's question. A run steered by
    another session (a lane taking a coordinator's messages) also counts when the user acted in
    any session of the client during it: `said` holds those times (`kept()`)."""
    own = [t for t, _ in s['said']]
    said = own if said is None else said
    # the start day's stamps (`edge`) only join runs that cross into the counted days
    edge, out, run = set(s.get('edge', ())), [], []
    for t in sorted(set(s['stamps']) | edge) + [None]:
        if run and (t is None or t - run[-1] > GAP):
            # a message just before the run started it
            near = lambda xs: any(run[0] - GAP <= x <= run[-1] for x in xs)  # noqa: E731
            if near(own) or (near(s.get('steered', ())) and near(said)):
                out += [x for x in run if x not in edge]
            run = []
        if t:
            run.append(t)
    return out


def kept(sessions):
    """The sessions with only their attended stamps, judged by the user actions in any session
    of the same client."""
    said = {}
    for s in sessions:
        said.setdefault(s['client'], []).extend(t for t, _ in s['said'])
    return [{**s, 'stamps': attended(s, said[s['client']])} for s in sessions]


def hours(ivs):
    """Length of the union of intervals, in hours."""
    total, end = dt.timedelta(0), dt.datetime.min
    for a, b in sorted(ivs):
        total += max(b - max(a, end), dt.timedelta(0))
        end = max(end, b)
    return total.total_seconds() / 3600


def report(sessions):
    """{day: (wall, {client: (total, [(session, share)])})}; an interval counts on its start day."""
    days = {}
    for s in sessions:
        for day, ivs in groupby(intervals(s['stamps']), key=lambda iv: iv[0].date()):
            days.setdefault(day, {}).setdefault(s['client'], []).append((s, list(ivs)))
    out = {}
    for day, clients in sorted(days.items()):
        totals = {}
        for client, items in clients.items():
            total = hours([iv for _, ivs in items for iv in ivs])
            own = [hours(ivs) for _, ivs in items]
            totals[client] = (total, [(s, o * total / sum(own)) for (s, _), o in zip(items, own)])
        wall = hours([iv for items in clients.values() for _, ivs in items for iv in ivs])
        out[day] = (wall, totals)
    return out


def collect(start, base=TRANSCRIPTS):
    """Sessions under ROOT, with their timestamps after `start` in local time."""
    cutoff = dt.datetime.combine(start + dt.timedelta(days=1), dt.time()).timestamp()
    sessions = []
    for f in base.glob('*/*.jsonl'):
        if f.stat().st_mtime < cutoff:
            continue
        s = {'id': f.stem, 'cwd': None, 'title': '', 'prompt': '', 'stamps': [], 'edge': [], 'said': [],
             'steered': []}
        with f.open(encoding='utf-8', errors='replace') as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    stamp = r.get('timestamp')
                    if stamp:
                        stamp = dt.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
                        stamp = stamp.astimezone().replace(tzinfo=None)
                except (ValueError, AttributeError):
                    continue  # not JSON, not an object, or a bad timestamp
                if s['cwd'] is None and r.get('cwd'):
                    s['cwd'] = Path(r['cwd'])
                if r.get('aiTitle'):
                    s['title'] = r['aiTitle']
                content = (r.get('message') or {}).get('content') if r.get('type') == 'user' else None
                if not s['prompt'] and isinstance(content, str) and not content.startswith('<'):
                    s['prompt'] = content
                # away_summary is written ~3 min after a turn while the user is idle: not work
                if stamp and r.get('subtype') != 'away_summary':
                    if stamp.date() > start:
                        s['stamps'].append(stamp)
                    elif stamp.date() == start:
                        s['edge'].append(stamp)
                    text = human(r)
                    # a permission the user decided (answers to Claude's questions included)
                    pd = r.get('permissionDecision')
                    decided = isinstance(pd, dict) and str(pd.get('source', '')).startswith('user')
                    if (text is not None or decided) and stamp.date() >= start:
                        s['said'].append((stamp, text))  # text None: an approval, not a message
                    origin = r.get('origin') if isinstance(r.get('origin'), dict) else {}
                    # another session's message (`uds:` socket); a subagent's hand-back names its id
                    if (origin.get('kind') == 'peer' and str(origin.get('from', '')).startswith('uds:')
                            and stamp.date() >= start):
                        s['steered'].append(stamp)
        if s['cwd'] is None or ROOT not in s['cwd'].parents:
            continue  # outside ROOT, or at ROOT itself
        rel = s['cwd'].relative_to(ROOT)
        s['client'], s['cwd'] = rel.parts[0], str(rel)
        sessions.append(s)
    return sessions


def project(cwd, root=ROOT):
    """The client alone, or client/repo when the client is a directory of repos.

    A worktree counts as its main repository; a directory git does not know (or no longer
    exists) is the client alone."""
    client = root / cwd.relative_to(root).parts[0]
    if cwd == client or (client / '.git').exists():
        return client.name
    git = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--git-common-dir'],
                         capture_output=True, text=True)
    # relative to cwd in a main repo, absolute in a worktree; git resolves symlinks
    repo, base = (cwd / git.stdout.strip()).resolve().parent, client.resolve()
    if git.returncode or base not in repo.parents:
        return client.name
    return f'{client.name}/{repo.relative_to(base).parts[0]}'


# (?<![^\W_]): a keyword may follow `_` (DB_PASSWORD) but not a letter or digit; `_KEY` and the
# like may follow it (SECRET_KEY=)
SECRET = re.compile(r'(?i)(?<![^\W_])((?:password|passwd|pwd|pass(?=\s{0,3}[:=])|пароль|secret|token|токен|bearer'
                    r'|api[_ -]?key)(?:_[a-z]{1,20}){0,3})([^\w"\']{1,12})(?:"[^"\n]{0,200}"|\'[^\'\n]{0,200}\'|\S+)')
# an env assignment whose name ends like a credential: PGPASSWORD=, STRIPE_KEY=, MYSQL_PWD=
# upper case also takes `KEY` (STRIPE_KEY=, KEY=); lower case leaves `key` out (sort_key=name)
ENV_CRED = re.compile(r'\b((?:[A-Z][A-Z0-9_]{0,40})?(?:PASSWORD|PASSWD|PWD|PASS|PHRASE|SECRET|TOKEN|KEY)='
                      r'|(?i:[a-z][a-z0-9_]{0,40})?(?i:password|passwd|pwd|pass|phrase|secret|token)=)'
                      r'(?!\[redacted\])(?:"[^"\n]{0,200}"|\'[^\'\n]{0,200}\'|\S+)')
# credentials on a command line: curl -u user:pass, mysql -pPASS
CLI_CRED = re.compile(r'((?:^|\s)(?:-u\s*|--user[ =])[^\s:]{1,64}:)\S+'
                      r'|(\bmysql\w*\b[^\n|;&]{0,200}?\s-p)\S+')
PEM = re.compile(r'-----BEGIN [A-Z ]{1,40}-----.*?(?:-----END [A-Z ]{1,40}-----|$)', re.S)
PHRASE = re.compile(r'(?i)(?<![^\W_])(?:seed|сид|mnemonic|мнемоник[а-яё]*)(?![^\W_])')
# the password runs to the last `@` before the host (`p@ss`, `pa/ss`, `pa#ss` hide whole); a `/`
# followed by `?` or `#` before the `@` means a path and a query, not a password
URL_CRED = re.compile(r'(?<=://)[^:/\s@]{0,64}:(?:[^\s/]{1,128}|[^\s?#]{1,128})'
                      r'(?=@[^@\s/]{1,253}(?:[/?#\s]|$))')
TOKEN = re.compile(r'[A-Za-z0-9+/_=-]{32,}|\bAKIA[0-9A-Z]{16}\b')
# a bare password pasted on its own: a word of 6+ with a letter and one of #$%^&~,
# except an env variable ($TIMELOG_DATA) or an issue reference (issue#123)
MIXED = re.compile(r'(?<!\S)(?!\$\{?[A-Z_][A-Z0-9_]*\}?[.,;:]?(?!\S))(?!\w+#\d+[.,;:]?(?!\S))'
                   r'(?=[^\s/]*[A-Za-z])(?=[^\s/]*[#$%^&~])[^\s/]{6,}(?!\S)')


def long_token(m):
    """A 32+ run is a secret, except a path: slashes, no digit-and-capital mix, and no segment of
    20+ with a digit (a lowercase token in a URL)."""
    t = m.group()
    mixed = any(c.isdigit() for c in t) and any(c.isupper() for c in t)
    path = '/' in t and not mixed and not any(
        len(x) >= 20 and any(c.isdigit() for c in x) for x in t.split('/'))
    return t if path else '[redacted]'


def redact(text):
    """Hide what looks like a credential: the word after a password or token keyword, the rest of
    the paragraph after a seed keyword, URL credentials, a word mixing letters with #$%^&~, and
    any run of 32+ token characters (commit SHAs too).

    shortcut: keyword- and shape-based, so it over-hides prose ("token reset", a paragraph about
    seeding a database) and misses an unlabeled plain-letter password; upgrade if a secret gets
    through."""
    text = SECRET.sub(r'\1\2[redacted]', PEM.sub('[redacted]', text))
    text = URL_CRED.sub('[redacted]', ENV_CRED.sub(r'\1[redacted]', text))
    text = CLI_CRED.sub(lambda m: (m.group(1) or m.group(2)) + '[redacted]', text)
    # a seed phrase is often one word per line: hide the rest of the paragraph
    paras = text.split('\n\n')
    for i, para in enumerate(paras):
        m = PHRASE.search(para)
        if m:
            paras[i] = para[:m.end()] + ' [redacted]'
    text = '\n\n'.join(paras)
    return MIXED.sub('[redacted]', TOKEN.sub(long_token, text))


def prompts(day, name):
    """The user's messages on DAY in sessions of project NAME, redacted, one per line."""
    day = dt.date.fromisoformat(day)
    client, _, repo = name.partition('/')
    repos = sorted((d.name for d in (ROOT / client).iterdir() if d.is_dir()), key=len, reverse=True) \
        if (ROOT / client).is_dir() else []
    out = []
    for s in collect(day - dt.timedelta(days=1)):
        p = project(ROOT / s['cwd'])
        parts = Path(s['cwd']).parts
        # a deleted worktree is the client alone to project(); its directory name still says the
        # repo: the longest repo name it equals or starts with followed by `-`
        owner = next((r for r in repos if len(parts) > 1
                      and (parts[1] == r or parts[1].startswith(r + '-'))), None)
        if p != name and not (p == client and repo and owner == repo):
            continue
        for t, text in s['said']:
            if t.date() == day and text is not None:
                text = redact(text)
                out.append(f"{t:%H:%M} [{s['id'][:8]}] {' '.join(text.split())[:400]}")
    print('\n'.join(sorted(out)) or 'no messages')


def read_marker():
    return dt.date.fromisoformat(MARKER.read_text().strip())


def today():
    """A day is over GAP after midnight: an interval from 23:50 may still close at 00:10."""
    return (dt.datetime.now() - GAP).date()


def draft(since=None):
    start = dt.date.fromisoformat(since) if since else read_marker()
    end = today() - dt.timedelta(days=1)
    rows = {}
    for line in CSV.read_text(encoding='utf-8').splitlines()[1:]:
        date, name = line.split(',', 2)[:2]
        rows.setdefault((date, name.split('/')[0]), []).append(line)
    print(f'range: after {start} through {end}')
    sessions = collect(start)
    attended_sessions = kept(sessions)
    kept_report = report(attended_sessions)
    idle = {s['id']: (s, k['stamps']) for s, k in zip(sessions, attended_sessions)}

    def day_hours(stamps, day):
        return hours([iv for iv in intervals(stamps) if iv[0].date() == day])
    for day, (_, measured) in report(sessions).items():
        if day > end:
            continue
        wall, clients = kept_report.get(day, (0, {}))
        print(f'{day}  wall clock {wall:.2f} h')
        for client in sorted(measured):
            total, shares = clients.get(client, (0, []))
            left = measured[client][0] - total
            print(f'  {client}  {total:.2f} h' + (f'  (unattended {left:.2f} h left out)' if left >= 0.01 else ''))
            for row in rows.get((str(day), client), []):
                print(f'    csv: {row}')
            for s, share in sorted(shares, key=lambda x: -x[1]):
                prompt = ' '.join(s['prompt'].split())[:80]
                print(f"    {share:.2f}  {project(ROOT / s['cwd'])}  {s['cwd']}  {s['title']}  | {prompt}")
            for s, kept_stamps in idle.values() if left >= 0.01 else ():
                u = day_hours(s['stamps'], day) - day_hours(kept_stamps, day) if s['client'] == client else 0
                if u >= 0.01:
                    print(f"    +{u:.2f} unattended  {project(ROOT / s['cwd'])}  {s['cwd']}  {s['title']}")


# the harness renders systemMessage dim: \e[22m cancels the dim, then bold yellow
LOUD = '\x1b[22;1;33m'


def hook():
    """SessionStart: notice of days after the marker and before today with activity."""
    try:
        if (os.environ.get('CLAUDE_CODE_ENTRYPOINT', '').startswith('sdk-')
                or not Path(json.load(sys.stdin)['cwd']).is_relative_to(ROOT)):
            return
        sessions = collect(read_marker())
        attended_report = report(kept(sessions))
        # a day of unattended time only still shows (≈0.0 h): the user may add it back
        days = [(d, sum(total for total, _ in attended_report.get(d, (0, {}))[1].values()))
                for d in report(sessions) if d < today()]
        if days:
            listed = ', '.join(f'{d:%d.%m} ≈{h:.1f} h' for d, h in days)
            print(json.dumps({'systemMessage': f'{LOUD}⏱ unconfirmed: {listed} — /timelog\x1b[0m'}))
    except Exception as e:
        print(json.dumps({'systemMessage': f'{LOUD}⏱ timelog: script error ({e}) — /timelog\x1b[0m'}))


def test():
    def t(hm, day=1):
        return dt.datetime(2026, 10, day, *map(int, hm.split(':')))

    def sess(client, *stamps):
        return {'client': client, 'cwd': client, 'title': '', 'prompt': '', 'stamps': list(stamps),
                'said': []}

    oct1 = dt.date(2026, 10, 1)
    # Overlapping sessions of one client count once; of two clients, for each.
    a = sess('acme', t('10:00'), t('10:10'), t('10:20'))
    b = sess('acme', t('10:10'), t('10:20'), t('10:30'))
    c = sess('solo', t('10:00'), t('10:15'))
    wall, clients = report([a, b, c])[oct1]
    acme, shares = clients['acme']
    assert math.isclose(acme, 0.5), acme
    assert math.isclose(sum(share for _, share in shares), acme), shares
    assert math.isclose(clients['solo'][0], 0.25)
    assert math.isclose(wall, 0.5), wall
    # Gaps just under and over GAP.
    assert math.isclose(hours(intervals([t('10:00'), t('10:20')])), 1 / 3)
    assert intervals([t('10:00'), t('10:20:01')]) == []
    # An interval crossing midnight counts on the day it starts.
    r = report([sess('acme', t('23:50'), t('00:05', 2))])
    assert list(r) == [oct1] and math.isclose(r[oct1][0], 0.25), r
    # Duplicate stamps are no activity.
    assert report([sess('acme', t('10:00'), t('10:00'))]) == {}
    # attended(): a run with a user message stays whole; a run without one goes.
    s = sess('acme', t('10:00'), t('10:15'), t('10:30'), t('11:00'), t('11:10'))
    s['said'] = [(t('10:15'), 'go')]
    assert attended(s) == [t('10:00'), t('10:15'), t('10:30')], attended(s)
    # a message just before a run (the previous day's, at the start day) keeps it
    s = sess('acme', t('00:00', 2), t('00:15', 2))
    s['said'] = [(t('23:50'), 'go')]
    assert attended(s) == s['stamps'], attended(s)
    s['said'] = [(t('23:30'), 'go')]
    assert attended(s) == [], attended(s)
    # a run from the start day (`edge`) into the next keeps its message; edge stamps are not counted
    s['edge'], s['said'] = [t('23:30'), t('23:50')], [(t('23:00'), 'go')]
    s['edge'].insert(0, t('23:15'))
    assert attended(s) == s['stamps'], attended(s)
    # redact(): keyword values, a seed line, long tokens; ordinary text stays.
    assert redact('ssh root@h пароль: hunter2 then') == 'ssh root@h пароль: [redacted] then'
    assert redact('seed: abandon ability able') == 'seed [redacted]'
    assert redact('key ' + 'a' * 40) == 'key [redacted]'
    assert redact('[3:57 PM] Ann: Pa55word#') == '[3:57 PM] Ann: [redacted]'
    assert redact('DB_PASSWORD=hunter2 ok') == 'DB_PASSWORD=[redacted] ok'
    assert redact('SECRET_KEY=abc123xyz') == 'SECRET_KEY=[redacted]'
    for x in ('PGPASSWORD=hunter2 psql', 'export STRIPE_KEY=rk_test_1 x', 'MYSQL_PWD=h2 x'):
        assert 'h2' not in redact(x) and 'hunter2' not in redact(x) and 'rk_' not in redact(x), x
    assert redact('PASSWORD:    hunter2') == 'PASSWORD:    [redacted]'
    assert redact('pass: hunter2, pass the test') == 'pass: [redacted] pass the test'
    assert redact('Authorization: Bearer abc123') == 'Authorization: Bearer [redacted]'
    assert redact('mysql://root:pa/ss@h') == 'mysql://[redacted]@h'
    assert redact('postgres://admin:p@ss@db/x') == 'postgres://[redacted]@db/x'
    assert redact('https://h:8443/api?u=ann@x.org') == 'https://h:8443/api?u=ann@x.org'
    assert redact('password: "correct horse" x') == 'password: [redacted] x'
    assert 'hunter' not in redact('export pgpassword=hunter2; PASS_PHRASE=hunter3')
    assert redact('curl -u admin:hunter2 h') == 'curl -u admin:[redacted] h'
    assert redact('mysql -h db -phunter2 x') == 'mysql -h db -p[redacted] x'
    assert 'hunter' not in redact('curl -uadmin:hunter2 h; mysqldump -phunter2 db')
    assert redact('redis://:hunter2@h:6379') == 'redis://[redacted]@h:6379'
    assert redact('https://u:pa#ss@h/x') == 'https://[redacted]@h/x'
    assert redact('KEY=abc primary_key=id sort_key=name') == 'KEY=[redacted] primary_key=id sort_key=name'
    assert 'abcdef0123' not in redact('https://ghp_' + 'abcdef0123' * 4 + '@github.com/x')
    assert redact('a\n-----BEGIN PRIVATE KEY-----\nMIIE\nxyz\n-----END PRIVATE KEY-----\nb') == 'a\n[redacted]\nb'
    assert redact('seed phrase:\n1. abandon\n2. ability\n\nnext') == 'seed [redacted]\n\nnext'
    key = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
    assert redact('KEY ' + key) == 'KEY [redacted]'
    assert redact('/Users/me/projects/timelog/docs/design') == '/Users/me/projects/timelog/docs/design'
    assert redact('password:\nhunter2') == 'password:\n[redacted]'
    assert redact('my seed:\nabandon ability\n\nnext') == 'my seed [redacted]\n\nnext'
    assert redact('postgres://u:hunter2@db/x') == 'postgres://[redacted]@db/x'
    assert redact('fix the map, PR #12 in a/b#c, cd $TIMELOG_DATA, issue#123') == \
        'fix the map, PR #12 in a/b#c, cd $TIMELOG_DATA, issue#123'
    # kept(): a lane steered by another session counts while the user acts in any session of
    # its client; a loop with no steering does not, nor a lane while the user acts elsewhere
    lane = sess('acme', t('10:00'), t('10:15'))
    lead = sess('acme', t('10:05'))
    lead['said'] = [(t('10:05'), 'go')]
    assert kept([lane, lead])[0]['stamps'] == []
    lane['steered'] = [t('10:00')]
    assert kept([lane, lead])[0]['stamps'] == lane['stamps']
    assert kept([{**lane, 'client': 'solo'}, lead])[0]['stamps'] == []
    # collect(): the real transcript shape.
    with tempfile.TemporaryDirectory() as tmp:
        proj = Path(tmp, '-home-projects-acme')
        proj.mkdir()

        def utc(x):
            return x.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')

        def write(name, records, mtime=None):
            f = proj / name
            f.write_text('\n'.join(json.dumps(r) for r in records) + '\nnot json\n[1]\n',
                         encoding='utf-8')
            if mtime:
                os.utime(f, (mtime.timestamp(), mtime.timestamp()))

        web = str(ROOT / 'acme' / 'web')
        write('a.jsonl', [
            {'type': 'queue-operation', 'timestamp': utc(t('09:00'))},  # first record: no cwd
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('23:55')),
             'message': {'content': '<command-name>/rev'}},
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('10:00', 2)),
             'message': {'content': 'fix the map'}},
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('10:05', 2)), 'isMeta': True,
             'origin': {'kind': 'peer'}, 'message': {'content': 'Another Claude session sent'}},
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('10:06', 2)),
             'origin': {'kind': 'human'}, 'message': {'content': '<command-name>/timelog'}},
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('10:07', 2)), 'origin': {'kind': 'human'},
             'message': {'content': [{'type': 'image'}, {'type': 'text', 'text': 'see this'}]}},
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('10:08', 2)),
             'message': {'content': '<artifact-content-authored-by-others/> data'}},
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('10:09', 2)), 'message': {'content': []},
             'permissionDecision': {'decision': 'accept', 'source': 'user_temporary'}},
            {'type': 'user', 'cwd': web, 'timestamp': utc(t('10:10', 2)), 'message': {'content': []},
             'permissionDecision': {'decision': 'accept', 'source': 'config'}},
            {'type': 'ai-title', 'aiTitle': 'Map fix'},
            {'type': 'assistant', 'cwd': web, 'timestamp': utc(t('10:15', 2))},
            {'type': 'system', 'subtype': 'away_summary', 'cwd': web,
             'timestamp': utc(t('10:18', 2))},  # written while the user is idle
        ])
        pair = [utc(t('10:00', 2)), utc(t('10:10', 2))]
        write('root.jsonl', [{'type': 'user', 'cwd': str(ROOT), 'timestamp': x} for x in pair])
        write('old.jsonl', [{'type': 'user', 'cwd': web, 'timestamp': x} for x in pair],
              mtime=t('12:00'))
        sessions = collect(oct1, Path(tmp))
        assert len(sessions) == 1, sessions
        s = sessions[0]
        assert (s['client'], s['cwd'], s['title'], s['prompt']) == (
            'acme', 'acme/web', 'Map fix', 'fix the map'), s
        assert s['stamps'] == [t('10:00', 2), t('10:05', 2), t('10:06', 2), t('10:07', 2),
                               t('10:08', 2), t('10:09', 2), t('10:10', 2), t('10:15', 2)], s['stamps']
        assert [x for _, x in s['said']] == ['<command-name>/rev', 'fix the map',
                                             '<command-name>/timelog', 'see this', None], s['said']
    # project(): a repo client, a directory of repos, a worktree, a directory git does not know.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def git(*args):
            subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t',
                            '-c', 'commit.gpgsign=false', *args],
                           cwd=root, check=True, capture_output=True)

        for d in ('solo/src', 'acme/notes'):
            (root / d).mkdir(parents=True)
        git('init', '-q', 'solo')
        git('init', '-q', 'acme/web')
        git('-C', 'acme/web', 'commit', '-q', '--allow-empty', '-m', 'x')
        git('-C', 'acme/web', 'worktree', 'add', '-q', '../web-worktrees/fix')
        (root / 'acme/web/src').mkdir()
        dirs = ['solo/src', 'acme', 'acme/notes', 'acme/web', 'acme/web/src',
                'acme/web-worktrees/fix', 'acme/gone']
        names = [project(root / d, root) for d in dirs]
        assert names == ['solo', 'acme', 'acme', 'acme/web', 'acme/web', 'acme/web', 'acme'], names
    print('ok')


if __name__ == '__main__':
    cmd, *args = sys.argv[1:]
    {'hook': hook, 'draft': draft, 'prompts': prompts, 'test': test}[cmd](*args)
