import json
import os
import subprocess

import pytest

from casecrash import core
from casecrash.cli import main, EXIT_ERROR, render_json, render_text
from casecrash.core import IndexEntry, find_collisions, scan, read_index, NotAGitRepo
from conftest import add_text, git


def entries(*names):
    return [IndexEntry(n if isinstance(n, bytes) else n.encode(), b'100644', str(i).encode(), b'0') for i, n in enumerate(names)]


def kinds(*names):
    return {c.kind for c in find_collisions(entries(*names))}


def test_directory_collisions_and_suppression():
    c = find_collisions(entries('A/B/c', 'a/b/d'))
    assert [(x.kind, x.names) for x in c] == [('directory-case', [b'A', b'a'])]
    assert 'A/B/c' in c[0].detail
    assert kinds('Foo/A.txt', 'foo/a.txt') == {'directory-case', 'case'}
    assert kinds('foo', 'Foo/bar') == {'file-directory'}
    assert kinds('foo', 'foo/bar') == {'file-directory'}
    assert kinds('café/a', 'cafe\u0301/b') == {'directory-normalization'}


def test_mixed_groups():
    assert kinds('CAFÉ.md', 'café.md', 'cafe\u0301.md') == {'case+normalization'}
    c = find_collisions(entries('CAFÉ/a', 'café/b', 'cafe\u0301/c'))[0]
    assert c.kind == 'directory-case+normalization'
    assert c.platforms == ['macOS', 'Windows']


@pytest.mark.parametrize('a,b,collision', [('Σ','ς',True), ('ſ','s',True), ('É','é',True), ('ﬀ','ff',False), ('İ','i',False), ('ß','ss',False)])
def test_simple_fold(a, b, collision):
    assert bool(find_collisions(entries(a, b))) == collision


@pytest.mark.parametrize('name', ['CON.txt', 'com0', 'LPT¹.log', 'CONIN$', 'a:b', 'x?', 'x\x01', 'x.', 'x ', 'x\\y', '', '.', '..'])
def test_windows_bad(name):
    assert 'windows-incompatible' in kinds(name)


@pytest.mark.parametrize('name', ['console.txt', 'com10.txt', '.gitignore', 'file.tar.gz', 'git~2', 'my.git', '.github', '.gitmodules'])
def test_safe_components(name):
    assert not find_collisions(entries(name))


@pytest.mark.parametrize('name', ['.git', '.GIT. ', '.git:stream', 'GIT~1'])
def test_protected(name):
    c = [c for c in find_collisions(entries(name + '/x')) if c.kind == 'protected-path']
    assert len(c) == 1 and c[0].platforms == ['macOS', 'Windows', 'Linux']


def test_length_and_bad_bytes():
    assert not find_collisions(entries(b'a' * 255))
    c = find_collisions(entries(b'\xff' + b'a' * 255))[0]
    assert c.kind == 'path-too-long' and '256' in c.detail
    assert not find_collisions(entries(b'\xff'))


def test_gitlink_read_and_count(git_repo):
    git('update-index', '--add', '--cacheinfo', '160000,' + '1'*40 + ',vendor/lib', cwd=git_repo)
    es, count = read_index(str(git_repo))
    assert count == 1 and es[0].mode == b'160000'
    assert scan(str(git_repo)).files_scanned == 0


def test_bare_head_and_unborn(tmp_path, git_repo):
    bare = tmp_path / 'bare.git'
    git('init', '--bare', str(bare), cwd=tmp_path)
    assert scan(str(bare)).files_scanned == 0
    add_text(git_repo, 'A')
    add_text(git_repo, 'a')
    git('commit', '-m', 'test', cwd=git_repo)
    git('push', str(bare), 'HEAD:refs/heads/master', cwd=git_repo)
    result = scan(str(bare))
    assert result.repo_root == str(bare) and result.files_scanned == 2
    assert result.collisions[0].kind == 'case'


def test_missing_and_environment(git_repo, tmp_path, monkeypatch):
    with pytest.raises(NotAGitRepo, match='does not exist'):
        scan(str(tmp_path / 'missing'))
    (tmp_path / 'broken').symlink_to(tmp_path / 'missing')
    with pytest.raises(NotAGitRepo, match='does not exist'):
        scan(str(tmp_path / 'broken'))
    add_text(git_repo, 'A')
    add_text(git_repo, 'a')
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR', 'GIT_NAMESPACE', 'GIT_PREFIX'):
        monkeypatch.setenv(key, str(tmp_path / 'bad'))
    assert scan(str(git_repo)).files_scanned == 2


def test_root_spaces_and_single_lookup(tmp_path, monkeypatch):
    repo = tmp_path / 'repo  '
    repo.mkdir()
    git('init', cwd=repo)
    original = core.repo_root
    calls = []
    def wrapped(path):
        calls.append(path)
        return original(path)
    monkeypatch.setattr(core, 'repo_root', wrapped)
    assert scan(str(repo)).repo_root == str(repo)
    assert len(calls) == 1


def test_render_detail_and_broken_pipe(git_repo, monkeypatch):
    add_text(git_repo, 'CON')
    result = scan(str(git_repo))
    assert json.loads(render_json(result))['collisions'][0]['detail']
    assert 'reserved device' in render_text(result)
    class Broken:
        def write(self, text):
            raise BrokenPipeError()
    monkeypatch.setattr('sys.stdout', Broken())
    assert main([str(git_repo)]) == EXIT_ERROR


def test_detail_escapes_control_chars():
    c = find_collisions(entries('CON\x1b[31m.txt', 'Foo\n/a', 'foo/b'))
    assert all('\x1b' not in x.detail and '\n' not in x.detail for x in c)
