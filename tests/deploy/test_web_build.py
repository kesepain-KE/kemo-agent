import json
from pathlib import Path

import pytest

from web import web_build as build


def write(root: Path, name: str, body: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, 'utf-8')


def test_verified_build_covers_module_and_main_outputs_and_rolls_back_partial_switch(tmp_path, monkeypatch):
    root, stage = tmp_path / 'repo', tmp_path / 'stage'
    write(root, 'web/frontend/package-lock.json', '{}')
    write(root, 'web/web_build.py', '# example')
    for name in build.OUTPUTS:
        write(root, name + 'index.html', 'old')
        write(stage, name + 'index.html', 'new')
    write(stage, 'inputs.json', json.dumps(build.inputs(root)))
    rename = build._rename

    def interrupt(source, target):
        if source == stage / build.OUTPUTS[-1]:
            raise PermissionError('busy')
        rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(build, '_rename', interrupt)
        with pytest.raises(PermissionError):
            build.publish(root, stage, 'v22')
    assert all((root / name / 'index.html').read_text() == 'old' for name in build.OUTPUTS)
    build.publish(root, stage, 'v22')
    assert build.verify(root)['node_version'] == 'v22'
    with monkeypatch.context() as patch:
        patch.setattr(build, 'build_identity', lambda root: {'git_commit': 'a' * 40, 'git_branch': 'dots'})
        manifest = json.loads((root / build.MANIFEST).read_bytes())
        manifest.update(git_commit='a' * 40, git_branch='kemo-preview')
        write(root, build.MANIFEST, json.dumps(manifest))
        with pytest.raises(ValueError, match='identity'):
            build.verify(root, release=True)
    for name in ('web/frontend/package-lock.json', 'web/frontend/dist/index.html', build.OUTPUTS[1] + 'index.html'):
        path = root / name
        original = path.read_bytes()
        path.write_bytes(b'changed')
        with pytest.raises(ValueError):
            build.verify(root)
        path.write_bytes(original)
    write(root, build.MODULES[0] + '/src/main.js', '// changed')
    with pytest.raises(ValueError):
        build.verify(root)


@pytest.mark.parametrize(('branch', 'tag', 'reachable', 'accepted'), [
    ('main', '', True, True), ('kemo-preview', 'v2.2.0', True, False), ('dots', '', True, False),
    ('', 'v2.2.0', True, True), ('', 'v2.1.0', True, False), ('', 'v2.2.0', False, False),
])
def test_official_build_must_come_from_main(tmp_path, monkeypatch, branch, tag, reachable, accepted):
    write(tmp_path, 'version.json', json.dumps({'version': '2.2.0'}))
    values = {'branch': branch, 'rev-parse': 'a' * 40, 'merge-base': ('a' if reachable else 'b') * 40, 'tag': tag}
    monkeypatch.setattr(build, '_git', lambda root, command, *args: values[command])
    monkeypatch.setattr(build.subprocess, 'check_output', lambda *args, **kwargs: b'')
    manifest = build.build_identity(tmp_path)
    if accepted:
        build.require_official(tmp_path, manifest)
        monkeypatch.setattr(build.subprocess, 'check_output', lambda *args, **kwargs: b' M web/frontend/package.json')
    with pytest.raises(ValueError):
        build.require_official(tmp_path, manifest)
