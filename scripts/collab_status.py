"""Compare work with GitHub and local Git. Only --publish writes a status comment."""
import argparse
import ast
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REPO = 'FengKeXiang66/SpectrumAgent'
BOARDS = {'FengKeXiang66': 12, 'YeahLyU': 13}
BASE = 'refs/remotes/origin/master'
GH = shutil.which('gh') or str(Path(os.getenv('ProgramFiles', 'C:/Program Files')) / 'GitHub CLI/gh.exe')
MARK = '<!-- spectrumagent-work:v1 -->'
STATES = {'working': '开发中', 'review': '待交付', 'done': '已结束'}
CST = timezone(timedelta(hours=8))


def run(*args, data=None, codes=(0,)):
    p = subprocess.run(args, cwd=ROOT, input=data, capture_output=True, timeout=60,
                       encoding='utf-8', errors='replace')
    if p.returncode not in codes:
        raise RuntimeError(f'{Path(args[0]).name} {args[1]} 失败，退出码 {p.returncode}')
    return p


def git(*args):
    return run('git', *args).stdout.rstrip('\n')


def api(endpoint, method='GET', body=None, pages=False):
    opts = ['--paginate', '--slurp'] if pages else []
    data = None
    if body is not None:
        opts += ['--input', '-']
        data = json.dumps({'body': body})
    raw = run(GH, 'api', '--hostname', 'github.com', '-X', method,
              *opts, endpoint, data=data).stdout
    result = json.loads(raw)
    return [row for page in result for row in page] if pages else result


def listing(endpoint):
    sep = '&' if '?' in endpoint else '?'
    return api(f'repos/{REPO}/{endpoint}{sep}per_page=100', pages=True)


def public_name(name):
    return (len(name) <= 200 and '..' not in name
            and re.fullmatch(r'(?:[\w-]+/)*[\w-][\w.-]*', name)
            and not re.search(r'(?i)(?:project_context|credential|secret|token|password|\.pem$|\.key$)', name))


def check_scope(scope):
    path, _, func = scope.partition('::')
    if (not public_name(path) or not re.fullmatch(r'(?:[\w]+\.)*[\w]+', func or '_')
            or scope.endswith('::') or not path.endswith(('.py', '.rs', '.ts', '.tsx', '.mjs', '.js',
                                                            '.css', '.md', '.ps1', '.toml', '.yml', '.yaml', '.json'))):
        raise ValueError('范围须是可公开的相对源码路径，可加 ::函数')


def render(branch, state, scopes, agreed=''):
    body = f'{MARK}\n**{state}** · `{branch}`'
    for scope in scopes:
        body += f'\n- `{scope}`'
    if agreed:
        body += f'\n\n{agreed} 北京时间，本人口头确认上述分工。'
    return body


def parse(body):
    lines = body.splitlines()
    match = re.fullmatch(r'\*\*(开发中|待交付|已结束)\*\* · `([^`]+)`', lines[1]) if len(lines) > 1 else None
    if not match:
        raise ValueError('无法识别状态评论')
    state, branch = match.groups()
    scopes = [line[3:-1] for line in lines if line.startswith('- `')]
    agreed = lines[-1][:16] if re.fullmatch(r'[\d-]{10} \d\d:\d\d 北京时间，本人口头确认上述分工。', lines[-1]) else ''
    for scope in scopes:
        check_scope(scope)
    if not public_name(branch) or not scopes or body != render(branch, state, scopes, agreed):
        raise ValueError('状态含其他内容，不覆盖')
    return branch, state, scopes, agreed


def board(owner):
    number = BOARDS[owner]
    return [c for c in listing(f'issues/{number}/comments')
            if c['user']['login'] == owner and c['body'].startswith(MARK)]


def publish(owner, branch, action, scopes, agreed):
    if not public_name(branch) or branch == 'master' or api('user')['login'] != owner:
        raise ValueError('检查当前分支和本人 gh 账号')
    number = BOARDS[owner]
    issue = api(f'repos/{REPO}/issues/{number}')
    if (issue['state'] != 'open' or issue['title'] != f'[开发状态] {owner}'
            or 'pull_request' in issue or issue['user']['login'] != 'FengKeXiang66'):
        raise ValueError('固定状态栏不匹配')
    for scope in scopes:
        check_scope(scope)
    existing = [c for c in board(owner) if parse(c['body'])[0] == branch]
    if len(existing) > 1:
        raise ValueError('同一分支有重复状态，请先核对')
    old = existing[0] if existing else None
    now = datetime.now(CST)
    when = ''
    if old:
        _, _, previous, stamp = parse(old['body'])
        if action == 'done':
            scopes = previous
        if scopes == previous:
            when = stamp
    if not scopes or (action == 'done' and not old):
        raise ValueError('开工须显式指定可公开范围，结束须已有本人记录')
    body = render(branch, STATES[action], scopes, now.strftime('%Y-%m-%d %H:%M') if agreed else when)
    if old and body == old['body'] and updated(old).date() == now.date():
        return old['html_url']
    if old:
        url = f"repos/{REPO}/issues/comments/{int(old['id'])}"
        current = api(url)
        if current['user']['login'] != owner or current['body'] != old['body'] or current['updated_at'] != old['updated_at']:
            raise ValueError('评论已变化，重新核对')
        result = api(url, 'PATCH', body)
    else:
        result = api(f'repos/{REPO}/issues/{number}/comments', 'POST', body)
    if result['user']['login'] != owner or result['body'] != body:
        raise ValueError('请复核状态发布回执')
    return result['html_url']


def updated(comment):
    return datetime.fromisoformat(comment['updated_at'].replace('Z', '+00:00')).astimezone(CST)


def files(*args):
    return set(git(*args, '-z', '--').split('\0')) - {''}


def diff(*refs):
    return files('diff', '--no-renames', '--name-only', *refs)


def functions(path, base, head=None):
    """Map overlapping Python edits to their enclosing function in the common source."""
    if not path.endswith('.py'):
        return set()
    try:
        tree = ast.parse(git('show', f'{base}:{path}'))
        patch = git('diff', '--no-ext-diff', '-U0', base, *([head] if head else []), '--', path)
    except (RuntimeError, SyntaxError, ValueError):
        return set()  # New, binary or unsupported file: keep the file-level warning.
    spans = [(int(n), int(n) + max(1, int(count or '1')) - 1)
             for n, count in re.findall(r'^@@ -(\d+)(?:,(\d+))? \+', patch, re.M)]
    names = set()
    for parent in [tree, *[n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]]:
        for node in parent.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                    a <= node.end_lineno and b >= node.lineno for a, b in spans):
                names.add(f'{parent.name}.{node.name}' if isinstance(parent, ast.ClassDef) else node.name)
    return names


def grouped(scopes):
    result = defaultdict(set)
    for scope in scopes:
        path, _, name = scope.partition('::')
        result[path].update([name] if name else [])
    return result


def compare(local, remote, base, source, head=None):
    findings = []
    for path in sorted(local.keys() & remote.keys()):
        ours = local[path] | functions(path, base)
        theirs = remote[path] | (functions(path, *head) if head else set())
        same = sorted(ours & theirs)
        if same:
            findings.append(f'红 同函数，暂停重叠部分 {path}::{", ".join(same)} ({source})')
        else:
            findings.append(f'黄 同文件，核对函数与契约 {path} ({source})')
    return findings


def preview(master, dirty):
    if dirty:
        return '未提交或未跟踪改动未纳入预演，请在干净分支复核'
    result = run('git', 'merge-tree', '--write-tree', '--name-only', '-z', master, 'HEAD', codes=(0, 1))
    if result.returncode:
        paths = result.stdout.split('\0', 1)[1].split('\0\0')[0].split('\0')
        return '合并冲突 ' + ', '.join(paths)
    print('合并预演通过（已提交 HEAD 对 origin/master）')
    return ''


def inspect(args):
    branch = git('branch', '--show-current')
    master = git('rev-parse', BASE)
    base = git('merge-base', master, 'HEAD')
    head = git('rev-parse', 'HEAD')
    dirty = diff('HEAD') | diff('--cached') | files('ls-files', '--others', '--exclude-standard')
    actual = diff(base, head) | dirty
    local = grouped([*actual, *args.scopes])
    print(f'本地 {branch or "detached"} {head[:9]} / origin/master {master[:9]}')
    print('实际改动', sorted(actual), '其中未提交或未跟踪', sorted(dirty))
    if args.publish:
        print('本人状态', publish(args.owner, branch, args.publish, sorted(set(args.scopes)), args.agreed))
    else:
        args.owner = api('user')['login']

    missing, risks = [], []
    for owner, number in BOARDS.items():
        active = 0
        comments = board(owner)
        for comment in comments:
            name, state, scopes, _ = parse(comment['body'])
            if state == STATES['done']:
                continue
            active += 1
            stamp = updated(comment)
            stale = stamp.date() < datetime.now(CST).date()
            print(f'#{number} {owner} {name} {state} {stamp:%m-%d %H:%M}', scopes)
            if stale:
                missing.append(f'#{number} {name} 非当日状态，需核对')
            if name != branch or owner != args.owner:
                risks.extend(compare(local, grouped(scopes), base, f'#{number} {name}'))
        if not active:
            print(f'#{number} {owner} 无活跃记录，未推送范围未知')

    branches = {b['name']: b['commit']['sha'] for b in listing('branches')}
    if branches.get('master') != master:
        missing.append('origin/master 过期，请 git fetch origin')
    if base != master:
        upstream = diff(base, master)
        print('分支创建后主线改动', sorted(upstream))
        risks.extend(compare(local, grouped(upstream), base, 'origin/master', (base, master)))
    pulls = listing('pulls?state=open')
    pr_files = {}
    for pr in pulls:
        num = int(pr['number'])
        changes = listing(f'pulls/{num}/files')
        paths = {p for f in changes for p in (f['filename'], f.get('previous_filename')) if p}
        if len(changes) >= 3000:
            missing.append(f'PR #{num} 清单可能截断')
        ref = pr['head']
        print(f"PR #{num} {ref['label']} {ref['sha'][:9]}", sorted(paths))
        if (ref.get('repo') or {}).get('full_name') != REPO or branches.get(ref['ref']) != ref['sha']:
            risks.extend(compare(local, grouped(paths), base, f'PR #{num}'))
        else:
            pr_files.setdefault(ref['ref'], set()).update(paths)
            if pr['base']['ref'] != 'master':
                missing.append(f'PR #{num} 的目标分支不为 master，单独复核')

    for name, sha in branches.items():
        if name == 'master':
            continue
        try:
            common = git('merge-base', master, sha)
            if common == sha:
                continue
            if name == branch:
                if git('merge-base', sha, head) != sha:
                    missing.append(f'当前分支 {name} 有未整合的远端提交')
                continue
            paths = diff(common, sha)
            print(f'分支 {name} {sha[:9]}', sorted(paths))
            risks.extend(compare(local, grouped(paths), base, name, (common, sha)))
        except RuntimeError:
            missing.append(f'{name} {sha[:9]} 缺少提交或共同基线，请 git fetch origin')
            risks.extend(compare(local, grouped(pr_files.get(name, ())), base, name))
    if args.verify:
        if branches.get('master') == master:
            warning = preview(master, dirty)
            if warning:
                missing.append(warning)
        else:
            missing.append('未对最新主线预演')
    for message in sorted(set(risks + missing)):
        print(message)
    if not risks:
        print('可见范围未发现同路径交集。另核对跨文件契约、目标及未推送改动。')
    return 2 if missing else int(bool(risks))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scopes', nargs='*', help='相对路径或路径::函数')
    parser.add_argument('--verify', action='store_true', help='对已提交 HEAD 做合并预演')
    parser.add_argument('--owner', choices=BOARDS, help='本人 GitHub 账号')
    parser.add_argument('--publish', choices=STATES, help='仅更新本人当前分支的公开状态')
    parser.add_argument('--agreed', action='store_true', help='记录本人已口头确认本次分工')
    args = parser.parse_args()
    if (args.publish and not args.owner) or (args.agreed and not args.publish):
        parser.error('发布需要 --owner，口头留痕需要 --publish')
    try:
        origin = git('remote', 'get-url', 'origin').removesuffix('.git')
        if origin.lower() not in {f'https://github.com/{REPO}'.lower(), f'git@github.com:{REPO}'.lower()}:
            raise ValueError('origin 与目标仓库不符')
        return inspect(args)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError, TypeError) as e:
        print('协作核对不完整，请检查 Git、gh 登录及网络。', str(e) if isinstance(e, (RuntimeError, ValueError)) else type(e).__name__)
        return 2


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.exit(main())
