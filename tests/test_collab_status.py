"""Offline collaboration tests. Git operations are confined to a temporary repository."""
from datetime import datetime, timedelta
import os
import subprocess
import sys

import pytest

from scripts import collab_status as cs


ME, PEER = cs.BOARDS
BRANCH = 'codex/local'
INITIAL = 'class Item:\n    def first(self):\n        return 1\n\n    def second(self):\n        return 2\n'


def comment(login, text, hours=0):
    return dict(user={'login': login}, body=text, id=123, html_url='test-url',
                updated_at=(datetime.now(cs.CST) - timedelta(hours=hours)).isoformat())


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # Never use the invoking checkout's index, objects, hooks or remote.
    for key in list(os.environ):
        if key.startswith('GIT_'):
            monkeypatch.delenv(key)
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setattr(cs, 'ROOT', tmp_path)
    git = cs.git
    git('init', '-b', 'master')
    git('config', 'user.email', 'local@example.invalid')
    git('config', 'user.name', 'Fixture')
    git('remote', 'add', 'origin', f'https://github.com/{cs.REPO}.git')
    (tmp_path / 'item.py').write_text(INITIAL, encoding='utf-8')
    git('add', 'item.py')
    git('commit', '-m', 'base')
    git('update-ref', cs.BASE, 'HEAD')
    git('switch', '-c', BRANCH)
    pages = {'branches': [{'name': 'master', 'commit': {'sha': git('rev-parse', cs.BASE)}}],
             'pulls?state=open': [], 'issues/12/comments': [], 'issues/13/comments': []}
    monkeypatch.setattr(cs, 'listing', pages.__getitem__)

    def readonly(endpoint, *args, **kwargs):
        assert endpoint == 'user' and not args and not kwargs
        return {'login': ME}

    monkeypatch.setattr(cs, 'api', readonly)
    return pages


def invoke(monkeypatch, *args):
    monkeypatch.setattr(sys, 'argv', ['collab_status.py', *args])
    return cs.main()


def change(root, first, value):
    path = root / 'item.py'
    path.write_text(INITIAL.replace('return 1' if first else 'return 2', f'return {value}'), encoding='utf-8')
    cs.git('commit', '-am', f'edit {value}')


@pytest.mark.parametrize('same,level', [(True, '红 同函数'), (False, '黄 同文件')])
def test_actual_diffs_include_remote_without_pr_and_local_commit(repo, monkeypatch, capsys, same, level):
    cs.git('switch', '-c', 'peer')
    change(cs.ROOT, same, 30)
    repo['branches'].append({'name': 'peer', 'commit': {'sha': cs.git('rev-parse', 'HEAD')}})
    cs.git('switch', BRANCH)
    change(cs.ROOT, True, 42)
    assert invoke(monkeypatch) == 1
    output = capsys.readouterr().out
    assert level in output and ('Item.first' in output) == same


def test_rename_staged_unstaged_untracked_and_fork(repo, monkeypatch, capsys):
    cs.git('mv', 'item.py', 'other.py')
    (cs.ROOT / 'other.py').write_text('# changed', encoding='utf-8')
    (cs.ROOT / 'new.py').write_text('# new', encoding='utf-8')
    repo['pulls?state=open'] = [dict(number=15, head=dict(sha='1' * 40, label='fork:new', repo=None))]
    repo['pulls/15/files'] = [dict(filename='renamed.py', previous_filename='item.py'), dict(filename='new.py')]
    assert invoke(monkeypatch) == 1
    output = capsys.readouterr().out
    assert output.count('黄 同文件') == 2 and 'other.py' in output
    assert invoke(monkeypatch, '--verify') == 2
    assert '未跟踪改动未纳入预演' in capsys.readouterr().out


def test_preview_clean_and_real_master_conflict_does_not_switch_or_stage(repo, monkeypatch, capsys):
    assert invoke(monkeypatch, '--verify') == 0
    change(cs.ROOT, True, 8)
    cs.git('switch', 'master')
    change(cs.ROOT, True, 9)
    cs.git('update-ref', cs.BASE, 'HEAD')
    repo['branches'][0]['commit']['sha'] = cs.git('rev-parse', 'HEAD')
    cs.git('switch', BRANCH)
    before = cs.git('rev-parse', 'HEAD')
    assert invoke(monkeypatch, '--verify') == 2
    output = capsys.readouterr().out
    assert '合并预演通过' in output and '合并冲突 item.py' in output
    assert 'Item.first (origin/master)' in output
    assert cs.git('rev-parse', 'HEAD') == before and not cs.git('status', '--porcelain')


def test_status_scope_only_own_author_one_per_branch_and_stale(repo, monkeypatch, capsys):
    text = cs.render('feature', '开发中', ['item.py::Item.first'])
    repo['issues/13/comments'] = [comment('random', text)]
    repo['issues/12/comments'] = [comment(ME, cs.render(BRANCH, '开发中', ['item.py']))]
    assert invoke(monkeypatch, 'item.py::Item.first') == 0
    repo['issues/13/comments'].append(comment(PEER, text))
    assert invoke(monkeypatch, 'item.py::Item.first') == 1
    assert '红 同函数' in capsys.readouterr().out
    repo['issues/13/comments'] = [comment(PEER, text, hours=25)]
    assert invoke(monkeypatch, 'item.py') == 2
    assert '非当日' in capsys.readouterr().out


@pytest.mark.parametrize('path', ['../a.py', 'C:/app/a.py', 'a.py\nmore', '.env', '.runtime/private.py',
                                  'PROJECT_CONTEXT.md', 'private.key', 'a.py::a`', 'a.py::a/x', 'a.py::'])
def test_bad_scope_not_publishable(path):
    with pytest.raises(ValueError):
        cs.check_scope(path)


def test_publish_updates_own_comment_preserves_other_branch_and_manual_notes(repo, monkeypatch):
    comments = repo['issues/12/comments']
    comments.append(comment(ME, cs.render('side', '开发中', ['other.py'])))
    writes = []

    def fake(endpoint, method='GET', body=None):
        if endpoint == 'user':
            return {'login': ME}
        if endpoint.endswith('/issues/12'):
            return dict(title=f'[开发状态] {ME}', state='open', user={'login': ME})
        if method == 'GET':
            assert endpoint.endswith('/issues/comments/123')
            return comments[-1]
        writes.append(method)
        item = comment(ME, body)
        if method == 'POST':
            assert endpoint.endswith('/issues/12/comments')
            comments.append(item)
        else:
            assert endpoint.endswith('/issues/comments/123')
            comments[-1] = item
        return item

    monkeypatch.setattr(cs, 'api', fake)
    (cs.ROOT / 'unrelated.py').write_text('# never publish', encoding='utf-8')
    with pytest.raises(ValueError):
        cs.publish(PEER, BRANCH, 'working', ['item.py'], False)
    with pytest.raises(ValueError):
        cs.publish(ME, 'master', 'working', ['item.py'], False)
    with pytest.raises(ValueError):
        cs.publish(ME, BRANCH, 'working', [], False)
    for agreed in (True, False):
        cs.publish(ME, BRANCH, 'working', ['item.py'], agreed)
    cs.publish(ME, BRANCH, 'review', ['item.py'], False)
    cs.publish(ME, BRANCH, 'done', [], False)
    assert writes == ['POST', 'PATCH', 'PATCH'] and len(comments) == 2
    assert '已结束' in comments[-1]['body'] and '本人口头确认' in comments[-1]['body']
    assert 'unrelated' not in comments[-1]['body'] and 'other.py' in comments[0]['body']
    comments[-1]['body'] += '\n本人补充'
    with pytest.raises(ValueError):
        cs.publish(ME, BRANCH, 'working', ['item.py'], False)
    assert len(writes) == 3


def test_incomplete_or_stale_data_never_reports_clean_preview(repo, monkeypatch, capsys):
    repo['branches'][0]['commit']['sha'] = '0' * 40
    repo['branches'].append({'name': 'new', 'commit': {'sha': '1' * 40}})
    assert invoke(monkeypatch, '--verify') == 2
    output = capsys.readouterr().out
    assert '缺少提交' in output and '过期' in output and '预演通过' not in output
    monkeypatch.setattr(cs, 'listing', lambda _: (_ for _ in ()).throw(subprocess.TimeoutExpired('gh', 60)))
    assert invoke(monkeypatch) == 2
    assert '不完整' in capsys.readouterr().out


def test_unfetched_branch_keeps_pr_file_warnings(repo, monkeypatch, capsys):
    head = '2' * 40
    repo['branches'].append(dict(name='peer', commit={'sha': head}))
    repo['pulls?state=open'] = [dict(number=16, base={'ref': 'master'}, head=dict(
        sha=head, label='team:peer', ref='peer', repo={'full_name': cs.REPO}))]
    repo['pulls/16/files'] = [{'filename': 'item.py'}]
    assert invoke(monkeypatch, 'item.py') == 2
    out = capsys.readouterr().out
    assert '缺少提交' in out and '黄 同文件' in out


def test_peer_can_update_only_peer_board_with_own_login(repo, monkeypatch):
    writes = []

    def peer_api(endpoint, method='GET', body=None):
        if endpoint == 'user':
            return {'login': PEER}
        if method == 'GET':
            assert endpoint.endswith('/issues/13')
            return dict(title=f'[开发状态] {PEER}', state='open', user={'login': ME})
        writes.append((endpoint, method))
        return comment(PEER, body)

    monkeypatch.setattr(cs, 'api', peer_api)
    cs.publish(PEER, 'feat/peer', 'working', ['item.py::Item.second'], False)
    assert writes == [(f'repos/{cs.REPO}/issues/13/comments', 'POST')]
