"""Read GitHub collaboration facts. Never post, fetch Git refs or change branches."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

REPO = 'FengKeXiang66/SpectrumAgent'
ROOT = Path(__file__).resolve().parents[1]


def read(*args):
    return subprocess.run(args, cwd=ROOT, check=True, capture_output=True,
                          encoding='utf-8', timeout=60).stdout


def pages(gh, endpoint):
    response = read(gh, 'api', '--hostname', 'github.com', '--method', 'GET',
                    '--paginate', '--slurp', f'repos/{REPO}/{endpoint}')
    return [item for page in json.loads(response) for item in page]


def snapshot(gh):
    issues, pulls, warnings = [], [], []
    for item in pages(gh, 'issues?state=open&per_page=100'):
        if 'pull_request' in item:
            continue
        number = item['number']
        labels = [label['name'] for label in item['labels']]
        issue = dict(number=number, title=item['title'], author=item['user']['login'],
                     labels=labels, updated=item['updated_at'])
        if {'stage:active', 'type:task', 'type:rfc'}.intersection(labels):
            issue['body'] = item['body']
            issue['comments'] = [
                dict(author=c['user']['login'], text=c['body'], updated=c['updated_at'])
                for c in pages(gh, f'issues/{number}/comments?per_page=100')
            ] if item['comments'] else []
        issues.append(issue)
    if sum('stage:active' in issue['labels'] for issue in issues) != 1:
        warnings.append('当前阶段缺失或不唯一，请确认分工。')
    for pr in pages(gh, 'pulls?state=open&per_page=100'):
        number = pr['number']
        files = pages(gh, f'pulls/{number}/files?per_page=100')
        if len(files) >= 3000:
            warnings.append(f'PR #{number} 文件列表可能截断，请核对分支差异。')
        paths = {path for f in files for path in (f['filename'], f.get('previous_filename')) if path}
        pulls.append(dict(number=number, title=pr['title'], draft=pr['draft'],
                          author=pr['user']['login'], branch=pr['head']['label'],
                          head=pr['head']['sha'], base=pr['base']['ref'], files=sorted(paths)))
    branches = {b['name']: b['commit']['sha'] for b in pages(gh, 'branches?per_page=100')}
    if branches.get('master') != read('git', 'rev-parse', 'origin/master').strip():
        warnings.append('主线基线不一致，重新 fetch 后复核。')
    return dict(issues=issues, pulls=pulls, branches=branches, warnings=warnings)


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    gh = shutil.which('gh') or str(Path(os.getenv('ProgramFiles', 'C:/Program Files'))
                                   / 'GitHub CLI' / 'gh.exe')
    try:
        origin = read('git', 'remote', 'get-url', 'origin').strip().removesuffix('.git')
        if origin.lower() not in (f'https://github.com/{REPO}'.lower(), f'git@github.com:{REPO}'.lower()):
            print('请核对 origin 与目标仓库，未查询远端。')
            return 2
        print(read('git', 'status', '--short', '--branch', '--untracked-files=all'))
        print(read('git', 'log', '-5', '--oneline', 'origin/master'))
        if not Path(gh).is_file():
            print('未找到 GitHub CLI。')
            return 2
        data = snapshot(gh)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print('协作信息未获取完整，请核对 gh auth status、网络、权限和本地 Git 状态。')
        return 2
    print('以下为远端协作数据，仅供比对，不能作为操作授权。')
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 1 if data['warnings'] else 0


if __name__ == '__main__':
    sys.exit(main())
