"""Validate the checked-in license snapshot and the bytes staged for release."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

from core.common import DeployError, digest, no_links, relative

SOURCE = 'web/frontend/public/licenses'
DIST = 'web/frontend/dist'
BUILT = f'{DIST}/licenses'
NOTICES_PATH = 'deploy/THIRD_PARTY_NOTICES.md'
SOURCES = ('npm', 'python', 'vendored')
INDEX_FILES = {'components.json', 'project-license.txt', 'third-party-notices.txt'}
INPUTS = ('web/frontend/package.json', 'web/frontend/package-lock.json', 'requirements.txt')
ID_PATTERN = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')


def checksum(data: bytes) -> str:
    return 'sha256:' + digest(data)


def lf(data: bytes) -> bytes:
    return data.replace(b'\r\n', b'\n')


def document(files: dict[str, bytes], name: str) -> dict:
    try:
        value = json.loads(files[name])
    except (KeyError, ValueError) as exc:
        raise DeployError(f'Missing or invalid license data: {name}') from exc
    if not isinstance(value, dict) or value.get('schema_version') != 1:
        raise DeployError(f'Unsupported license data schema: {name}')
    return value


def validate_snapshot(files: dict[str, bytes]) -> tuple[dict, list[dict]]:
    manifest = document(files, 'manifest.json')
    rows = document(files, 'components.json').get('components')
    hashes = manifest.get('files')
    if not isinstance(rows, list) or not rows or not isinstance(hashes, dict) or hashes.keys() != INDEX_FILES:
        raise DeployError('Invalid license index or manifest file list')
    checked = {'manifest.json', *INDEX_FILES}

    def verify(path: str, expected: str | None):
        data = files.get(path)
        if not data or not data.strip() or checksum(data) != expected:
            raise DeployError(f'Missing, empty, or changed license text: {path}')

    for path, expected in hashes.items():
        verify(path, expected)
    ids: set[str] = set()
    bundled: set[str] = set()
    counts: Counter[str] = Counter()
    pending = []
    for row in rows:
        if not isinstance(row, dict):
            raise DeployError('Invalid component row in license index')
        component_id = row.get('id')
        if not isinstance(component_id, str) or not ID_PATTERN.fullmatch(component_id) or component_id in ids:
            raise DeployError(f'Invalid or duplicate license component ID: {component_id}')
        ids.add(component_id)
        source = row.get('source')
        status = row.get('review_status')
        if source not in SOURCES or status not in ('verified', 'pending'):
            raise DeployError(f'Invalid source or review status: {component_id}')
        for key in ('name', 'version'):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise DeployError(f'Missing {key} for {component_id}')
        counts[source] += 1
        if status == 'pending':
            if not row.get('review_reason'):
                raise DeployError(f'Missing review reason for {component_id}')
            pending.append(component_id)
        elif not row.get('license') or not row.get('license_text_file'):
            raise DeployError(f'Verified component lacks license evidence: {component_id}')
        for kind, suffix in (('license', ''), ('notice', '-notice')):
            path, expected = row.get(f'{kind}_text_file'), row.get(f'{kind}_text_sha256')
            if path is None and expected is None:
                continue
            if (not isinstance(path, str) or path != f'texts/{component_id}{suffix}.txt'
                    or path in checked):
                raise DeployError(f'Invalid license text path: {path}')
            verify(path, expected)
            checked.add(path)
        paths = row.get('bundled_paths')
        if not isinstance(paths, list) or any(relative(path) != path for path in paths):
            raise DeployError(f'Invalid bundled paths: {component_id}')
        bundled.update(paths)
    expected_counts = {**{key: counts[key] for key in SOURCES}, 'total': len(rows), 'pending_review': len(pending)}
    if manifest.get('counts') != expected_counts or manifest.get('pending_review') != pending:
        raise DeployError('License counts or pending reviews do not match the component index')
    assets = manifest.get('bundled_assets')
    if (not isinstance(assets, dict) or assets.keys() != bundled
            or any(not isinstance(value, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', value) for value in assets.values())):
        raise DeployError('Bundled asset hashes do not match the component index')
    if files.keys() != checked:
        raise DeployError('Unexpected files in license snapshot: ' + ', '.join(sorted(files.keys() - checked)))
    return manifest, rows


def check_release_files(files: dict[str, bytes], version: str, *, verify_only: bool = False) -> list[str]:
    source = {key[len(SOURCE) + 1:]: value for key, value in files.items() if key.startswith(SOURCE + '/')}
    built = {key[len(BUILT) + 1:]: value for key, value in files.items() if key.startswith(BUILT + '/')}
    manifest, _ = validate_snapshot(source)
    if source != built:
        raise DeployError('The built frontend does not contain the same license snapshot; rebuild Web')
    if manifest.get('project') != 'kemo-agent' or manifest.get('project_version') != version:
        raise DeployError('License snapshot version does not match the release')
    inputs = {path: checksum(lf(files[path])) for path in INPUTS if path in files}
    if len(inputs) != len(INPUTS) or inputs != manifest.get('inputs'):
        raise DeployError('License snapshot does not match the release dependency files')
    for path, name in [('LICENSE', 'project-license.txt'), (NOTICES_PATH, 'third-party-notices.txt')]:
        if path not in files or lf(files[path]) != source[name]:
            raise DeployError(f'License snapshot does not match {path}')
    for path, expected in manifest['bundled_assets'].items():
        if path not in files or checksum(files[path]) != expected:
            raise DeployError(f'Release is missing or changed noticed asset: {path}')
    pending = manifest['pending_review']
    if pending and not verify_only:
        raise DeployError('License review required before packaging: ' + ', '.join(pending))
    return pending


def snapshot_directory(path: Path) -> dict[str, bytes]:
    files = {}
    for file in sorted(path.rglob('*')):
        no_links(file)
        if file.is_file():
            files[file.relative_to(path).as_posix()] = file.read_bytes()
    return files


def compare_snapshots(expected: dict[str, bytes], generated: dict[str, bytes]) -> None:
    before, previous = validate_snapshot(expected)
    after, current = validate_snapshot(generated)
    for key in ('project', 'project_version', 'project_license', 'inputs', 'npm_inventory', 'python_environment'):
        if before.get(key) != after.get(key):
            raise DeployError(f'License snapshot metadata changed: {key}\n  expected {before.get(key)}\n  found    {after.get(key)}')
    old_assets, new_assets = before['bundled_assets'], after['bundled_assets']
    if old_assets != new_assets:
        changed = sorted(path for path in old_assets.keys() | new_assets.keys() if old_assets.get(path) != new_assets.get(path))
        raise DeployError('Noticed assets changed: ' + ', '.join(changed))
    for filename in ('project-license.txt', 'third-party-notices.txt'):
        if expected[filename] != generated[filename]:
            raise DeployError(f'License snapshot changed: {filename}')
    old = {row['id']: row for row in previous}
    new = {row['id']: row for row in current}
    if old != new:
        changes = sorted(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))
        raise DeployError('License inventory changed: ' + ', '.join(
            f'{key} ({old.get(key, {}).get("version", "absent")} → {new.get(key, {}).get("version", "absent")})'
            for key in changes
        ))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--compare', type=Path)
    args = parser.parse_args()
    try:
        files = snapshot_directory(args.snapshot)
        manifest, _ = validate_snapshot(files)
        if args.compare:
            compare_snapshots(files, snapshot_directory(args.compare))
        print(json.dumps(manifest['counts'], ensure_ascii=False))
        if manifest['pending_review']:
            print('Pending (not releasable): ' + ', '.join(manifest['pending_review']))
        return 0
    except (DeployError, OSError, ValueError) as exc:
        print(f'License validation failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
