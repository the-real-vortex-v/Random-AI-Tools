#!/usr/bin/env python3
"""chatlog_recover - rebuild a source file from the OpenCode chat history.

The OpenCode session database stores every tool call a session made: full-file
`write` contents, `edit` replacements, and the exact shell command lines used
for fpctools edits.  When a file is lost without a backup, that history is the
only remaining record of how it was built.

The recovery is a replay:
  * `write` ops replace the working copy,
  * `edit` ops are applied as exact string replacements,
  * shell ops are replayed in a sandbox when --run-shell is given, with every
    project path rewritten into the sandbox so the live tree is never touched,
  * fragment directories referenced by the commands are mirrored with a
    modification-time gate, so a fragment created later in the session is not
    visible to an earlier command (the main source of replay divergence).

The tool never writes to the original file.  It emits the rebuilt file plus a
JSON report listing every applied/skipped operation, recorded-vs-replayed
fpctools target lines, and any divergence.  Shell replay is opt-in because the
commands come from a log and would otherwise be arbitrary code execution.

Usage:
  chatlog_recover.py list      [--db DB] [--project DIR]
  chatlog_recover.py timeline  FILE [--db DB] [--project DIR]
  chatlog_recover.py recover   FILE --out PATH [options]
  chatlog_recover.py versions  FILE --out-dir DIR [--range START..END] [options]

Run `recover --help` for the replay options.
"""

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

DEFAULT_DB = r"C:\Users\vv\.local\share\opencode\opencode.db"
DEFAULT_PROJECT = r"F:\Code\Vibe\uc3"

MUTATORS = (
    '-replace', '-insert', '-delete', '-rollback', '-restore', '-undo-entry',
    '-fix-indent', '-delete-stray', 'set-content', 'out-file', 'copy-item',
    'move-item', 'add-content', 'writealltext', 'writealllines',
)

TARGET_LINE = re.compile(r'insert at line (\d+)')
TARGET_RANGE = re.compile(r'-> [^:]+:(\d+)-(\d+)')
TARGET_LINES = re.compile(r'lines (\d+)\.\.(\d+)')
UNDO = re.compile(r"[&;]\s*[^&;]*?-undo-entry\s+\d+\s+[^&;]+;?", re.I)
ABS_DIR = re.compile(r"[A-Za-z]:\\[^\s'\";|)]*")

TIME_UNITS = {
    'ms': 1, 'msec': 1, 'msecs': 1, 'millisecond': 1, 'milliseconds': 1,
    's': 1000, 'sec': 1000, 'secs': 1000, 'second': 1000, 'seconds': 1000,
    'm': 60000, 'min': 60000, 'mins': 60000, 'minute': 60000, 'minutes': 60000,
    'h': 3600000, 'hr': 3600000, 'hrs': 3600000, 'hour': 3600000,
    'hours': 3600000,
    'd': 86400000, 'day': 86400000, 'days': 86400000,
    'w': 604800000, 'week': 604800000, 'weeks': 604800000,
}
REL_PART = re.compile(r'(\d+(?:\.\d+)?)\s*([a-z]+)')
TIME_HELP = ("epoch ms, ISO time (2026-12-19 01:40[:00[.5]]), "
             "'now', 'today', 'yesterday', or a relative offset such as "
             "-1min, -2h30m, -1d, -1:10:10.5 (h:m:s)")


def parse_time(text, now_ms=None):
    """Parse a --since/--until value into epoch milliseconds."""
    raw = str(text).strip()
    low = raw.lower()
    if low.startswith('--') or raw == '':
        raise argparse.ArgumentTypeError('bad time: %r' % text)
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if low in ('now', '.'):
        return now_ms
    if low == 'today':
        d = _dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return int(d.timestamp() * 1000)
    if low == 'yesterday':
        d = _dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return int(d.timestamp() * 1000) - 86400000
    if low.startswith('@'):
        try:
            n = int(low[1:])
        except ValueError:
            raise argparse.ArgumentTypeError('bad epoch: %r' % text)
        return n if n >= 10 ** 11 else n * 1000
    if raw[0] in '+-':
        sign = -1 if raw[0] == '-' else 1
        body = raw[1:].strip()
        if not body:
            raise argparse.ArgumentTypeError('bad offset: %r' % text)
        if ':' in body:
            parts = body.split(':')
            if len(parts) not in (2, 3):
                raise argparse.ArgumentTypeError('bad h:m:s offset: %r' % text)
            try:
                nums = [float(p) for p in parts]
            except ValueError:
                raise argparse.ArgumentTypeError('bad h:m:s offset: %r' % text)
            if any(n < 0 for n in nums):
                raise argparse.ArgumentTypeError('bad h:m:s offset: %r' % text)
            if len(parts) == 3:
                seconds = nums[0] * 3600 + nums[1] * 60 + nums[2]
            else:
                seconds = nums[0] * 60 + nums[1]
            return now_ms + sign * int(round(seconds * 1000))
        pos = 0
        total = 0.0
        for match in REL_PART.finditer(body):
            if body[pos:match.start()].strip():
                raise argparse.ArgumentTypeError('bad offset: %r' % text)
            unit = match.group(2)
            if unit not in TIME_UNITS:
                raise argparse.ArgumentTypeError('unknown time unit %r' % unit)
            total += float(match.group(1)) * TIME_UNITS[unit]
            pos = match.end()
        if body[pos:].strip() or total <= 0:
            raise argparse.ArgumentTypeError('bad offset: %r' % text)
        return now_ms + sign * int(round(total))
    try:
        moment = _dt.datetime.fromisoformat(raw.replace('Z', '+00:00'))
        return int(moment.timestamp() * 1000)
    except ValueError:
        pass
    if re.fullmatch(r'\d+(?:\.\d+)?', low):
        value = float(low)
        return int(value) if value >= 10 ** 11 else int(round(value * 1000))
    raise argparse.ArgumentTypeError('bad time: %r (use %s)' % (text, TIME_HELP))


def parse_range(text, now_ms=None):
    """Parse '-5..-3', '-1h..-30min' or 'ISO..ISO' into (since, until) ms.

    A bare number inside a range means minutes ago ('-5' = five minutes ago),
    because that is how a window is usually spoken. Everything else is parsed
    by parse_time.
    """
    raw = str(text).strip()
    parts = re.split(r'\s*(?:\.\.|\bto\b)\s*', raw, flags=re.I)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise argparse.ArgumentTypeError(
            'bad range: %r (use START..END, e.g. -5..-3 or -1h..-30min)' % text)

    def side(value):
        token = value.strip()
        if re.fullmatch(r'[+-]?\d+(?:\.\d+)?', token):
            token += 'min'
        return parse_time(token, now_ms)

    start = side(parts[0])
    end = side(parts[1])
    if start > end:
        raise argparse.ArgumentTypeError(
            'range start is after end: %r' % text)
    return start, end


def resolve_window(args, now_ms=None):
    since = getattr(args, 'since', None)
    until = getattr(args, 'until', None)
    window = getattr(args, 'range', None)
    if window is not None:
        if since is not None or until is not None:
            raise SystemExit('use either --range or --since/--until, not both')
        try:
            since, until = parse_range(window, now_ms)
        except argparse.ArgumentTypeError as exc:
            raise SystemExit(str(exc))
    return since, until


def normalize_argv(argv):
    """Turn `--until -1h` / `--range -5..-3` into = forms for argparse."""
    out = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if (item in ('--since', '--until', '--range') and index + 1 < len(argv)
                and argv[index + 1].startswith('-')
                and not argv[index + 1].startswith('--')):
            out.append(item + '=' + argv[index + 1])
            index += 2
            continue
        out.append(item)
        index += 1
    return out


def now_text():
    return _dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def norm_path(p):
    if not p:
        return ''
    return os.path.normcase(os.path.abspath(p)).replace('/', '\\')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def part_text(state):
    out = []
    content = state.get('content')
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get('type') == 'text':
                out.append(item.get('text', ''))
    if not out and isinstance(state.get('output'), str):
        out.append(state['output'])
    return '\n'.join(out)


def parse_part(data):
    try:
        obj = json.loads(data.decode('utf-8', 'replace'))
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    state = obj.get('state') or {}
    if not isinstance(state, dict):
        return None
    return {
        'name': obj.get('name', ''),
        'time': (obj.get('time') or {}).get('created', 0),
        'input': state.get('input') or {},
        'output': part_text(state),
    }


class History:
    """The live session database, opened read-only when possible."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.tmp = None
        if not os.path.isfile(db_path):
            raise SystemExit('session database not found: ' + db_path)
        try:
            uri = 'file:' + db_path.replace('\\', '/').replace('?', '%3F') + '?mode=ro'
            con = sqlite3.connect(uri, uri=True)
            con.execute('select count(*) from session_part where 0')
            con.close()
            self.db = db_path
        except sqlite3.Error:
            self.tmp = tempfile.mkdtemp(prefix='chatlog_recover_')
            self.db = os.path.join(self.tmp, 'opencode.db')
            shutil.copy2(db_path, self.db)
            for suffix in ('-wal', '-shm'):
                src = db_path + suffix
                if os.path.isfile(src):
                    shutil.copy2(src, self.db + suffix)

    def close(self):
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def parts(self):
        con = sqlite3.connect(self.db)
        try:
            con.text_factory = bytes
            cur = con.execute(
                "select message_id, ordinal, time_created, data from session_part "
                "where type = 'tool' order by time_created, ordinal")
            for mid, ordv, t, data in cur:
                obj = parse_part(data)
                if obj is None:
                    continue
                obj['message'] = mid.decode('utf-8', 'replace')
                obj['ordinal'] = ordv
                yield obj
        finally:
            con.close()


def target_matches(path_value, target_norm, rel_norm):
    p = path_value or ''
    if not p:
        return False
    pn = norm_path(p)
    if pn == target_norm:
        return True
    return pn.replace('\\', '/').endswith(rel_norm.lower())


def shell_mutates(cmd, target_norm, rel_norm):
    low = cmd.lower()
    if not any(key in low for key in MUTATORS):
        return False
    if target_norm in low or rel_norm.lower() in low:
        return True
    # Commands may cd into the target's directory and use the bare name.
    base = os.path.basename(target_norm)
    return base in low


def collect_ops(history, target, project_root):
    target_norm = norm_path(target)
    rel_norm = os.path.relpath(target_norm, project_root).replace('/', '\\')
    ops = []
    for part in history.parts():
        name = part['name']
        inp = part['input']
        if name in ('write', 'edit'):
            if target_matches(inp.get('path', ''), target_norm, rel_norm):
                op = {'kind': name, 'time': part['time'], 'output': part['output'],
                      'message': part['message']}
                if name == 'write':
                    op['content'] = inp.get('content', '')
                else:
                    op['old'] = inp.get('oldString', '')
                    op['new'] = inp.get('newString', '')
                    op['all'] = bool(inp.get('replaceAll', False))
                ops.append(op)
        elif name == 'shell':
            cmd = inp.get('command', '')
            if cmd and shell_mutates(cmd, target_norm, rel_norm):
                ops.append({'kind': 'shell', 'time': part['time'], 'command': cmd,
                            'output': part['output'], 'message': part['message']})
    return ops


def fmt_time(ms):
    try:
        return _dt.datetime.fromtimestamp(ms / 1000.0).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return str(ms)


def cmd_summary(cmd):
    one = ' '.join(cmd.split())
    return one[:110] + ('...' if len(one) > 110 else '')


def op_summary(op):
    if op['kind'] == 'write':
        return 'write %d bytes' % len(op['content'])
    if op['kind'] == 'edit':
        return 'edit old=%d new=%d%s' % (len(op['old']), len(op['new']),
                                         ' (all)' if op['all'] else '')
    return 'shell ' + cmd_summary(op['command'])


def cmd_list(args):
    history = History(args.db)
    since, until = resolve_window(args)
    try:
        seen = {}
        for part in history.parts():
            if since is not None and part['time'] < since:
                continue
            if until is not None and part['time'] >= until:
                continue
            name = part['name']
            if name not in ('write', 'edit'):
                continue
            path = (part['input'].get('path') or '').strip()
            if not path:
                continue
            key = norm_path(path)
            rec = seen.setdefault(key, {'path': path, 'writes': 0, 'edits': 0,
                                        'last': 0})
            if name == 'write':
                rec['writes'] += 1
            else:
                rec['edits'] += 1
            rec['last'] = max(rec['last'], part['time'])
        rows = sorted(seen.values(), key=lambda r: (-r['last'], r['path'].lower()))
        for rec in rows:
            print('%s  w=%-3d e=%-4d %s' % (fmt_time(rec['last']), rec['writes'],
                                            rec['edits'], rec['path']))
        print('\n%d source path(s)' % len(rows))
    finally:
        history.close()


def cmd_timeline(args):
    project_root = norm_path(args.project)
    ops = collect_ops(History(args.db), args.file, project_root)
    since, until = resolve_window(args)
    if since is not None:
        ops = [op for op in ops if op['time'] >= since]
    if until is not None:
        ops = [op for op in ops if op['time'] < until]
    for index, op in enumerate(ops, start=1):
        print('%4d  %s  %s' % (index, fmt_time(op['time']), op_summary(op)))
    print('\n%d operation(s)' % len(ops))
    shells = sum(1 for op in ops if op['kind'] == 'shell')
    if shells:
        print('%d shell operation(s) need --run-shell to replay' % shells)


def signature(text):
    items = []
    for line in text.splitlines():
        if '[ERROR]' in line:
            items.append('ERR')
        elif '[TARGET]' in line:
            m = TARGET_LINE.search(line)
            if m:
                items.append('LINE ' + m.group(1))
                continue
            m = TARGET_RANGE.search(line)
            if m:
                items.append('RANGE %s-%s' % (m.group(1), m.group(2)))
                continue
            m = TARGET_LINES.search(line)
            if m:
                items.append('RANGE %s-%s' % (m.group(1), m.group(2)))
        elif 'UNIT OK' in line:
            items.append('UNIT OK')
    dedup = []
    for item in items:
        if not dedup or dedup[-1] != item:
            dedup.append(item)
    return dedup


class Sandbox:
    """A disposable project tree plus gated mirrors of fragment directories."""

    def __init__(self, root, target):
        self.root = root
        self.target_dir = os.path.dirname(norm_path(target))
        self.project = os.path.join(root, 'project')
        self.frag = os.path.join(root, 'frag')
        os.makedirs(self.project, exist_ok=True)
        os.makedirs(self.frag, exist_ok=True)
        self.target_path = os.path.join(self.project, os.path.basename(target))

    def rewrite(self, cmd, op_time):
        cmd = re.sub(re.escape(self.target_dir), lambda _m: self.project,
                     cmd, flags=re.I)
        for literal in sorted(set(ABS_DIR.findall(cmd)), key=len, reverse=True):
            path = literal.rstrip('\\')
            low = norm_path(path)
            if low.startswith(norm_path(self.root)):
                continue
            if low == self.target_dir:
                continue
            if low.endswith('.exe') and os.path.isfile(path):
                continue
            replacement = self._mirror_token(path, op_time)
            if replacement and norm_path(replacement) != low:
                cmd = cmd.replace(literal, replacement)
        return cmd

    def _mirror_token(self, path, op_time):
        if os.path.isdir(path):
            return self._mirror(path, op_time)
        parent = os.path.dirname(path)
        while parent and not os.path.isdir(parent):
            parent = os.path.dirname(parent)
        if not parent:
            return ''
        if norm_path(parent) == self.target_dir:
            return ''
        mirror = self._mirror(parent, op_time)
        if not mirror:
            return ''
        return os.path.join(mirror, os.path.relpath(path, parent))

    def _mirror(self, path, op_time):
        try:
            entries = os.listdir(path)
        except OSError:
            return ''
        if len(entries) > 5000:
            print('WARNING: not mirroring large directory %s (%d entries)' %
                  (path, len(entries)), flush=True)
            return ''
        key = path.lower()
        base = hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]
        mirror = os.path.join(self.frag, base)
        if not os.path.isdir(mirror):
            os.makedirs(mirror, exist_ok=True)
            for name in os.listdir(path):
                src = os.path.join(path, name)
                if not os.path.isfile(src):
                    continue
                try:
                    mtime = os.path.getmtime(src) * 1000.0
                except OSError:
                    continue
                if mtime <= op_time:
                    shutil.copy2(src, os.path.join(mirror, name))
        else:
            for name in os.listdir(path):
                src = os.path.join(path, name)
                if not os.path.isfile(src):
                    continue
                try:
                    mtime = os.path.getmtime(src) * 1000.0
                except OSError:
                    continue
                dst = os.path.join(mirror, name)
                if mtime <= op_time:
                    if not os.path.exists(dst):
                        shutil.copy2(src, dst)
                elif os.path.exists(dst):
                    os.remove(dst)
        return mirror


def run_shell(cmd, cwd, timeout):
    proc = subprocess.Popen(
        ['pwsh', '-NoProfile', '-NonInteractive', '-Command', cmd],
        cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
        creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                       if os.name == 'nt' else 0))
    try:
        out, _ = proc.communicate(timeout=timeout)
        return out or '', proc.returncode
    except subprocess.TimeoutExpired:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                           capture_output=True)
        else:
            proc.kill()
        try:
            out, _ = proc.communicate(timeout=10)
        except Exception:
            out = ''
        return (out or '') + '\n[command timed out after %ds]' % timeout, -1


def cmd_recover(args):
    project_root = norm_path(args.project_root or args.project)
    target_norm = norm_path(args.file)
    out_path = os.path.abspath(args.out)
    if os.path.exists(out_path) and not args.force:
        raise SystemExit('output exists (use --force): ' + out_path)

    history = History(args.db)
    work = args.work or os.path.join(args.project, '_scratch', 'chatlog_recover',
                                     _dt.datetime.now().strftime('%Y%m%d_%H%M%S'))
    try:
        ops = collect_ops(history, target_norm, project_root)
        since, until = resolve_window(args)
        if since is not None:
            ops = [op for op in ops if op['time'] >= since]
        if until is not None:
            ops = [op for op in ops if op['time'] < until]
        if not args.base and (not ops or ops[0]['kind'] != 'write'):
            raise SystemExit('history does not start with a full write; '
                             'pass --base FILE and --since TIME')

        shutil.rmtree(work, ignore_errors=True)
        sandbox = Sandbox(work, target_norm)
        target = sandbox.target_path
        os.makedirs(os.path.dirname(target), exist_ok=True)
        base_applied = False
        if args.base:
            shutil.copy2(args.base, target)
            base_applied = True
            print('base: %s (%d bytes)' % (args.base, os.path.getsize(target)))

        applied = skipped = failed = 0
        diverged = []
        report_ops = []
        for index, op in enumerate(ops, start=1):
            if not args.quiet:
                print('%4d/%d %s %s' % (index, len(ops), fmt_time(op['time']),
                                        op_summary(op)), flush=True)
            if op['kind'] == 'write':
                data = op['content']
                with open(target, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(data)
                base_applied = True
                applied += 1
                report_ops.append({'index': index, 'time': op['time'],
                                   'kind': 'write', 'bytes': len(data)})
                continue
            if not base_applied:
                skipped += 1
                continue
            if op['kind'] == 'edit':
                text = open(target, encoding='utf-8').read()
                old, new = op['old'], op['new']
                count = text.count(old)
                if op['all']:
                    text = text.replace(old, new)
                elif count == 1:
                    text = text.replace(old, new, 1)
                else:
                    failed += 1
                    report_ops.append({'index': index, 'time': op['time'],
                                       'kind': 'edit', 'status': 'no-match',
                                       'matches': count})
                    print('%4d %s EDIT no-match (%d) %s' %
                          (index, fmt_time(op['time']), count, cmd_summary(old)))
                    if args.strict:
                        break
                    continue
                with open(target, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(text)
                applied += 1
                report_ops.append({'index': index, 'time': op['time'],
                                   'kind': 'edit', 'status': 'applied'})
                continue
            if not args.run_shell:
                skipped += 1
                report_ops.append({'index': index, 'time': op['time'],
                                   'kind': 'shell', 'status': 'skipped (no --run-shell)',
                                   'command': op['command'][:400]})
                continue
            cmd = op['command']
            note = ''
            if UNDO.search(cmd):
                cmd = UNDO.sub(' ', cmd)
                note = 'undo dropped'
                print('%4d %s WARNING: undo/restore dropped from replay' %
                      (index, fmt_time(op['time'])))
            cmd = sandbox.rewrite(cmd, op['time'])
            if args.echo:
                print('%4d %s SHELL %s' % (index, fmt_time(op['time']),
                                           cmd_summary(cmd)))
            try:
                out, rc = run_shell(cmd, sandbox.project, args.timeout)
            except subprocess.TimeoutExpired:
                out, rc = 'TIMEOUT', -1
            want = signature(op.get('output', ''))
            got = signature(out)
            same = [x for x in want if x != 'UNIT OK'] == \
                   [x for x in got if x != 'UNIT OK']
            if not same:
                diverged.append({'index': index, 'time': op['time'],
                                 'want': want, 'got': got,
                                 'command': cmd[:400]})
                print('%4d %s DIVERGENCE want=%s got=%s' %
                      (index, fmt_time(op['time']), want[:6], got[:6]))
            if rc != 0 and not out.strip():
                failed += 1
            else:
                applied += 1
            report_ops.append({'index': index, 'time': op['time'],
                               'kind': 'shell', 'rc': rc, 'match': same,
                               'note': note, 'command': cmd[:400]})
            if args.strict and not same:
                break

        if not os.path.isfile(target):
            raise SystemExit('replay produced no file; check the operation list')
        if args.verify:
            print('verify:', args.verify)
            try:
                out, rc = run_shell(args.verify, sandbox.project, args.timeout)
            except subprocess.TimeoutExpired:
                out, rc = 'TIMEOUT', -1
            print('verify exit=%d' % rc)
            if out.strip():
                print(out[-3000:])
        os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)
        shutil.copy2(target, out_path)
        report = {
            'file': target_norm,
            'out': out_path,
            'bytes': os.path.getsize(out_path),
            'sha256': sha256_file(out_path),
            'ops': len(ops),
            'applied': applied,
            'skipped': skipped,
            'failed': failed,
            'divergences': diverged,
            'work': work if args.keep_work else '(removed)',
            'ops_detail': report_ops,
        }
        report_path = out_path + '.recovery.json'
        with open(report_path, 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=1)
        print('\nrecovered %s' % out_path)
        print('bytes=%d sha256=%s' % (report['bytes'], report['sha256']))
        print('applied=%d skipped=%d failed=%d divergences=%d' %
              (applied, skipped, failed, len(diverged)))
        print('report: ' + report_path)
        if skipped or diverged:
            print('NOTE: review the report; skipped shell ops or divergences '
                  'mean the file is not final.')
        if args.keep_work:
            print('work kept: ' + work)
    finally:
        history.close()
        if not args.keep_work:
            shutil.rmtree(work, ignore_errors=True)


def cmd_versions(args):
    project_root = norm_path(args.project)
    target_norm = norm_path(args.file)
    out_dir = os.path.abspath(args.out_dir)
    since, until = resolve_window(args)
    if until is None:
        until = int(time.time() * 1000)
    if since is None:
        since = until - 3600000
    if os.path.isdir(out_dir) and os.listdir(out_dir) and not args.force:
        raise SystemExit('output directory not empty (use --force): ' + out_dir)
    os.makedirs(out_dir, exist_ok=True)

    history = History(args.db)
    work = args.work or os.path.join(args.project, '_scratch', 'chatlog_versions',
                                     _dt.datetime.now().strftime('%Y%m%d_%H%M%S'))
    try:
        ops = collect_ops(history, target_norm, project_root)
        ops = [op for op in ops if op['time'] < until]
        if not args.base and (not ops or ops[0]['kind'] != 'write'):
            raise SystemExit('history does not start with a full write; '
                             'pass --base FILE')
        shutil.rmtree(work, ignore_errors=True)
        sandbox = Sandbox(work, target_norm)
        target = sandbox.target_path
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if args.base:
            shutil.copy2(args.base, target)
        if not args.run_shell:
            print('NOTE: without --run-shell only write/edit ops are applied; '
                  'shell-edited states are incomplete')

        versions = []
        diverged = []
        failed = 0

        def snapshot(label, when):
            if not os.path.isfile(target):
                return
            digest = sha256_file(target)
            if versions and versions[-1]['sha256'] == digest:
                return
            number = len(versions) + 1
            stamp = _dt.datetime.fromtimestamp(when / 1000.0).strftime('%Y%m%d_%H%M%S')
            name = 'v%03d_%s_%s%s' % (number, stamp, label,
                                      os.path.splitext(target)[1])
            dst = os.path.join(out_dir, name)
            shutil.copy2(target, dst)
            versions.append({'version': number, 'time': when, 'label': label,
                             'file': dst, 'bytes': os.path.getsize(dst),
                             'sha256': digest})
            print('  v%03d  %s  %-6s %8d  %s' %
                  (number, fmt_time(when), label, os.path.getsize(dst), name),
                  flush=True)

        started = False
        for index, op in enumerate(ops, start=1):
            if op['time'] >= since and not started:
                snapshot('start', since)
                started = True
            if op['kind'] == 'write':
                with open(target, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(op['content'])
            elif op['kind'] == 'edit':
                text = open(target, encoding='utf-8').read()
                old, new = op['old'], op['new']
                count = text.count(old)
                if op['all']:
                    text = text.replace(old, new)
                elif count == 1:
                    text = text.replace(old, new, 1)
                else:
                    failed += 1
                    continue
                with open(target, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(text)
            else:
                if not args.run_shell:
                    continue
                cmd = op['command']
                if UNDO.search(cmd):
                    cmd = UNDO.sub(' ', cmd)
                cmd = sandbox.rewrite(cmd, op['time'])
                try:
                    out, rc = run_shell(cmd, sandbox.project, args.timeout)
                except Exception:
                    out, rc = '', -1
                want = signature(op.get('output', ''))
                got = signature(out)
                if [x for x in want if x != 'UNIT OK'] != \
                   [x for x in got if x != 'UNIT OK']:
                    diverged.append({'index': index, 'time': op['time'],
                                     'want': want, 'got': got})
            if op['time'] >= since:
                snapshot(op['kind'], op['time'])
            if index % 10 == 0 and not args.quiet:
                print('  ... %d/%d replayed' % (index, len(ops)), flush=True)
        if not started:
            snapshot('end', until)
        index_path = os.path.join(out_dir, 'versions.json')
        with open(index_path, 'w', encoding='utf-8') as f:
            json.dump({'file': target_norm, 'since': since, 'until': until,
                       'versions': versions, 'failed_edits': failed,
                       'divergences': diverged}, f, indent=1)
        print('\n%d version(s) in %s' % (len(versions), out_dir))
        print('failed edits: %d  divergences: %d' % (failed, len(diverged)))
        print('index: ' + index_path)
        if args.keep_work:
            print('work kept: ' + work)
    finally:
        history.close()
        if not args.keep_work:
            shutil.rmtree(work, ignore_errors=True)


def add_common(parser):
    parser.add_argument('--db', default=DEFAULT_DB,
                        help='OpenCode session database (default: %(default)s)')
    parser.add_argument('--project', default=DEFAULT_PROJECT,
                        help='project root used to resolve relative paths '
                             '(default: %(default)s)')


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='chatlog_recover',
        description='Rebuild a source file from the OpenCode chat history.')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('list', help='list source paths present in the history')
    add_common(p)
    p.add_argument('--range', help='window START..END, e.g. -5..-3 (minutes)')
    p.add_argument('--since', type=parse_time, help='only activity at/after: ' + TIME_HELP)
    p.add_argument('--until', type=parse_time, help='only activity before: ' + TIME_HELP)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser('timeline', help='show writes/edits/shell commands for a file')
    p.add_argument('file')
    p.add_argument('--range', help='window START..END, e.g. -5..-3 (minutes)')
    p.add_argument('--since', type=parse_time, help='only ops at/after: ' + TIME_HELP)
    p.add_argument('--until', type=parse_time, help='only ops before: ' + TIME_HELP)
    add_common(p)
    p.set_defaults(func=cmd_timeline)

    p = sub.add_parser('recover', help='replay the history into a new file')
    p.add_argument('file')
    p.add_argument('--out', required=True, help='recovered file to write')
    p.add_argument('--base', help='start from this copy instead of the first write')
    p.add_argument('--project-root',
                   help='project root rewritten into the sandbox (default: --project)')
    p.add_argument('--range', help='window START..END, e.g. -5..-3 (minutes)')
    p.add_argument('--since', type=parse_time,
                   help='only ops at/after: ' + TIME_HELP)
    p.add_argument('--until', type=parse_time,
                   help='only ops before: ' + TIME_HELP)
    p.add_argument('--run-shell', action='store_true',
                   help='replay logged shell edits in a sandbox (opt-in)')
    p.add_argument('--strict', action='store_true',
                   help='stop at the first edit mismatch or divergence')
    p.add_argument('--force', action='store_true', help='overwrite the output')
    p.add_argument('--keep-work', action='store_true',
                   help='keep the sandbox and fragment mirrors')
    p.add_argument('--work', help='sandbox directory (default: _scratch/...)')
    p.add_argument('--echo', action='store_true', help='print rewritten commands')
    p.add_argument('--quiet', action='store_true', help='hide per-operation progress')
    p.add_argument('--timeout', type=int, default=300,
                   help='seconds per shell command (default: %(default)s)')
    p.add_argument('--verify', help='command to run in the sandbox afterwards')
    add_common(p)
    p.set_defaults(func=cmd_recover)

    p = sub.add_parser('versions',
                       help='snapshot the file at every change in a time window')
    p.add_argument('file')
    p.add_argument('--out-dir', required=True,
                   help='directory for v001_..., v002_... snapshots')
    p.add_argument('--base', help='start from this copy instead of the first write')
    p.add_argument('--range', help='window START..END, e.g. -5..-3 (minutes) '
                                   'or -1h..-30min')
    p.add_argument('--since', type=parse_time,
                   help='window start (default: one hour before --until)')
    p.add_argument('--until', type=parse_time,
                   help='window end (default: now)')
    p.add_argument('--run-shell', action='store_true',
                   help='replay logged shell edits in a sandbox (opt-in)')
    p.add_argument('--force', action='store_true',
                   help='write into a non-empty output directory')
    p.add_argument('--keep-work', action='store_true',
                   help='keep the sandbox and fragment mirrors')
    p.add_argument('--work', help='sandbox directory (default: _scratch/...)')
    p.add_argument('--echo', action='store_true', help='print rewritten commands')
    p.add_argument('--quiet', action='store_true', help='hide progress lines')
    p.add_argument('--timeout', type=int, default=300,
                   help='seconds per shell command (default: %(default)s)')
    add_common(p)
    p.set_defaults(func=cmd_versions)

    args = parser.parse_args(normalize_argv(
        sys.argv[1:] if argv is None else argv))
    args.func(args)


if __name__ == '__main__':
    main()
