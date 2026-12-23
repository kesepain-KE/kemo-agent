from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'deploy'))
try:
    from core.common import DeployError, json_bytes
    from license_assets import (
        BUILT, DIST, INPUTS, NOTICES_PATH, SOURCE, check_release_files, checksum, compare_snapshots,
        lf, snapshot_directory, validate_snapshot,
    )
    from generate_license_assets import component
    from pack import main as pack_main, publishable
    from vendor_fd import REQUIRED as FD_FILES
    from vendor_simple import ASSETS
finally:
    sys.path.remove(str(ROOT / 'deploy'))

VERSION = '2.2.0'
BODY = 'texts/vendored-example.txt'
ASSET = 'provider/assets/example.bin'


def candidate(*, pending=False):
    files = {path: b'build input\n' for path in INPUTS}
    files.update({'LICENSE': b'Project license\n', NOTICES_PATH: b'Third party notices\n', ASSET: b'asset'})
    row = {
        'id': 'vendored-example', 'source': 'vendored', 'name': 'Example', 'version': '1.0', 'license': 'MIT',
        'review_status': 'pending' if pending else 'verified',
        'review_reason': 'Missing evidence' if pending else None,
        'license_text_file': BODY, 'license_text_sha256': checksum(b'Full legal text\n'), 'bundled_paths': [ASSET],
    }
    snapshot = {
        'components.json': json_bytes({'schema_version': 1, 'components': [row]}),
        'project-license.txt': files['LICENSE'],
        'third-party-notices.txt': files[NOTICES_PATH],
        BODY: b'Full legal text\n',
    }
    snapshot['manifest.json'] = json_bytes({
        'schema_version': 1, 'project': 'kemo-agent', 'project_version': VERSION, 'project_license': 'Apache-2.0',
        'counts': {'total': 1, 'npm': 0, 'python': 0, 'vendored': 1, 'pending_review': int(pending)},
        'pending_review': [row['id']] if pending else [],
        'inputs': {path: checksum(files[path]) for path in INPUTS},
        'files': {key: checksum(value) for key, value in snapshot.items() if key != BODY},
        'bundled_assets': {ASSET: checksum(files[ASSET])},
    })
    for root in (SOURCE, BUILT):
        files.update({f'{root}/{name}': value for name, value in snapshot.items()})
    return files


@pytest.mark.parametrize(('path', 'data', 'error'), [
    (f'{SOURCE}/{BODY}', None, 'Missing, empty, or changed license text'),
    (f'{SOURCE}/{BODY}', b'wrong body', 'Missing, empty, or changed license text'),
    (f'{BUILT}/{BODY}', b'wrong dist body', 'built frontend does not contain the same license snapshot'),
    (ASSET, b'changed binary', 'missing or changed noticed asset'),
    ('requirements.txt', b'other requirements', 'does not match the release dependency files'),
    (NOTICES_PATH, None, 'License snapshot does not match deploy/THIRD_PARTY_NOTICES.md'),
])
def test_release_rejects_incomplete_or_changed_license_material(path, data, error):
    files = candidate()
    if data is None:
        files.pop(path)
    else:
        files[path] = data
    with pytest.raises(DeployError, match=error):
        check_release_files(files, VERSION)


def test_snapshot_comparison_ignores_generation_stamp_but_reports_resolved_version_change():
    files = candidate()
    source = {key.removeprefix(SOURCE + '/'): data for key, data in files.items() if key.startswith(SOURCE + '/')}
    new = source.copy()
    manifest = json.loads(new['manifest.json'])
    manifest['generated_at'] = '2026-12-06T15:00:00Z'
    manifest['source_head'] = 'another-commit'
    new['manifest.json'] = json_bytes(manifest)
    compare_snapshots(source, new)
    index = json.loads(new['components.json'])
    index['components'][0]['version'] = '1.1'
    new['components.json'] = json_bytes(index)
    manifest['files']['components.json'] = checksum(new['components.json'])
    new['manifest.json'] = json_bytes(manifest)
    with pytest.raises(DeployError, match='vendored-example .*1.0.*1.1'):
        compare_snapshots(source, new)


def test_source_inventory_includes_the_bundled_tokenizer_license():
    source = snapshot_directory(ROOT / SOURCE)
    manifest, rows = validate_snapshot(source)
    assert manifest['inputs'] == {path: checksum(lf((ROOT / path).read_bytes())) for path in INPUTS}
    for path, digest in manifest['bundled_assets'].items():
        if not path.startswith(DIST + '/'):
            assert checksum((ROOT / path).read_bytes()) == digest, path
    assert publishable(NOTICES_PATH)
    assert not publishable('THIRD_PARTY_NOTICES.md')
    assert publishable('store/runtime/service.py')
    assert publishable('store/README.md')
    assert not publishable('store/data/users/alice/private.yaml')
    assert source['third-party-notices.txt'] == lf((ROOT / NOTICES_PATH).read_bytes())
    data = {row['id']: row for row in rows}
    assert data['vendored-simple']['license_choice'] == 'MIT'
    assert data['vendored-fd']['license'] == 'MIT OR Apache-2.0'
    assert data['python-requests']['notice_text_file'] in source
    tokenizer = data['vendored-deepseek-v4-tokenizer']
    assert tokenizer['license'] == 'MIT'
    assert tokenizer['review_status'] == 'verified'
    assert tokenizer['modified'] is True
    assert manifest['pending_review'] == []
    archive, = tokenizer['bundled_paths']
    member = 'deepseek_v4_tokenizer/'
    with zipfile.ZipFile(ROOT / archive) as bundle:
        assert set(bundle.namelist()) == {member + 'tokenizer.json', member + 'LICENSE'}
        license_text = bundle.read(member + 'LICENSE')
    assert b'Copyright (c) 2023 DeepSeek' in license_text
    assert lf(license_text) in source[tokenizer['license_text_file']]


@pytest.mark.parametrize('pending', [False, True])
def test_pack_writes_identical_release_bytes_for_all_channels_only_when_reviewed(tmp_path, capsys, pending):
    root, out = tmp_path / 'repo', tmp_path / 'artifacts'
    files = candidate(pending=pending)
    files.update({
        'version.json': json_bytes({'version': VERSION}),
        'config/global_config.yaml': b'{}\n',
        'start_web.py': b'# fixture',
        'setup.py': b'# fixture',
        'deploy/deploy.py': b'# fixture',
        'deploy/deploy.yaml': (ROOT / 'deploy/deploy.yaml').read_bytes(),
        'deploy/core/cli.py': b'# fixture',
        'deploy/core/common.py': b'# fixture',
        'web/frontend/dist/index.html': b'<!doctype html>',
    })
    native = 'run/infra/sqlite_simple/'
    suffixes = {'windows': 'dll', 'linux': 'so', 'darwin': 'dylib'}
    required = {native + f'{name}/libsimple.{suffixes[name.split("-")[0]]}' for name in ASSETS}
    required.update(native + 'dict/' + name + '.utf8' for name in ('jieba.dict', 'hmm_model', 'user.dict', 'idf', 'stop_words'))
    required.update(native + name for name in ('LICENSE.simple', 'LICENSE.cppjieba', 'README.md'))
    files.update({name: b'vendored fixture' for name in required | FD_FILES})
    for name in ('npm/package.json', 'npm/bin/kemo.cjs', 'npm/README.md', 'docker/Dockerfile',
                 'docker/entrypoint.py', 'docker/healthcheck.py', 'docker/.dockerignore'):
        files[f'deploy/{name}'] = (ROOT / 'deploy' / name).read_bytes()
    for name, body in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    from web.web_build import MANIFEST, OUTPUTS, build_identity, inputs, outputs
    (root / 'web/web_build.py').write_text('# build fixture')
    for folder in OUTPUTS[:-1]:
        target = root / folder / 'index.html'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('<!doctype html>')
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Local fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-q', '--allow-empty', '--no-gpg-sign', '-m', 'Fixture baseline'], check=True)
    (root / MANIFEST).write_bytes(json_bytes({
        'schema_version': 1, **inputs(root), 'files': outputs(root), **build_identity(root),
    }))
    args = ['--repo', str(root), '--out', str(out), '--include-untracked']
    assert pack_main([*args, '--check-release']) == 0
    assert not out.exists()
    if pending:
        assert pack_main(args) == 1
        assert 'License review required before packaging: vendored-example' in capsys.readouterr().err
        assert not out.exists()
        return
    assert pack_main(args) == 0
    released = out / VERSION
    archive = released / f'kemo-agent-release-{VERSION}.zip'
    assert archive.read_bytes() == (released / 'npm/release.zip').read_bytes() == (released / 'docker/release.zip').read_bytes()
    with zipfile.ZipFile(archive) as bundle:
        origin = json.loads(bundle.read('release-manifest.json'))['provenance']
        assert origin['development'] and origin['source_commit'] == build_identity(root)['git_commit']
        assert origin['web_source_hash'] == inputs(root)['source_hash']
        for name in ('LICENSE', NOTICES_PATH, *(f'{root}/{BODY}' for root in (SOURCE, BUILT))):
            assert bundle.read('tree/' + name) == files[name]


def test_python_license_metadata_normalizes_only_line_endings():
    def generated(raw):
        return component('python', 'example', '1.0', raw, [('license', b'full body')], license='MIT')

    canonical = generated('first\n\nsecond\n')
    assert generated('first\r\n\r\nsecond\r\n') == canonical
    assert generated('first\nsecond\n') != canonical
    assert generated('first\n\nsecond modified\n') != canonical
